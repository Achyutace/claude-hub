"""ntfy 的 HTTP 客户端，bus.py 和 files.py 共用。直连服务器，不走系统代理（代理一关就断，且长连接常被代理掐掉）。"""
import http.client
import json
import socket
import ssl
import urllib.parse
from pathlib import Path

from .core import HubError

MAX_FILE = 20 * 1024 * 1024  # 服务器限制：单个附件 20M


class NtfyError(HubError):
    """status 是 HTTP 状态码；None 表示没连上或连接中断。"""

    def __init__(self, text: str, status=None):
        super().__init__(text)
        self.status = status


class Client:
    def __init__(self, server: str, token: str):
        u = urllib.parse.urlsplit(server)
        if u.scheme not in ("http", "https") or not u.hostname or u.path.strip("/"):
            raise HubError(f"连接 ntfy：server 应形如 https://域名，实际是 {server}")
        self._u, self._token = u, token

    @classmethod
    def from_config(cls, cfg: dict) -> "Client":
        p = Path(cfg["token_file"]).expanduser()
        if not p.is_file():
            raise HubError(f"连接 ntfy：token 文件 {p} 不存在")
        token = p.read_text().strip()
        if not token:
            raise HubError(f"连接 ntfy：token 文件 {p} 是空的")
        return cls(cfg["server"], token)

    def _conn(self, timeout: float):
        if self._u.scheme == "https":
            return http.client.HTTPSConnection(self._u.hostname, self._u.port, timeout=timeout,
                                               context=ssl.create_default_context())
        return http.client.HTTPConnection(self._u.hostname, self._u.port, timeout=timeout)

    def _open(self, step: str, method: str, path: str, body=None, headers=None, timeout: float = 20):
        """返回 (连接, 响应, 套接字)，调用方负责关连接。状态码不是 200 就抛错。"""
        c = self._conn(timeout)
        try:
            c.connect()
            sock = c.sock
            c.request(method, path, body=body, headers={"Authorization": f"Bearer {self._token}", **(headers or {})})
            r = c.getresponse()
            if r.status != 200:
                raise NtfyError(f"{step}：服务器回 {r.status} {r.read(300).decode('utf-8', 'replace').strip()}", r.status)
            return c, r, sock
        except (OSError, http.client.HTTPException) as e:
            c.close()
            raise NtfyError(f"{step}：连不上 {self._u.netloc}（{type(e).__name__}: {e}）")
        except NtfyError:
            c.close()
            raise

    def publish(self, topic: str, body, headers=None, timeout: float = 20) -> dict:
        """发一条。body 是 bytes，或已打开的二进制文件（需在 headers 里给 Content-Length）。返回服务器登记的事件。"""
        step = f"发到 {topic}"
        c, r, _ = self._open(step, "POST", f"/{topic}", body, headers, timeout)
        try:
            return json.loads(r.read())
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise NtfyError(f"{step}：读回应失败（{type(e).__name__}: {e}）")
        finally:
            c.close()

    def attach(self, topic: str, path: Path, tag: str, timeout: float = 300) -> dict:
        """把文件作为附件发到频道。远端文件名固定，真名写在消息引用里，不靠服务器转述。"""
        size = path.stat().st_size
        if size > MAX_FILE:
            raise HubError(f"上传附件：{path.name} 有 {size} 字节，超过 ntfy 单个 {MAX_FILE} 字节的上限")
        with path.open("rb") as f:
            ev = self.publish(topic, f, {"Filename": "hub.bin", "Tags": tag, "Content-Length": str(size),
                                         "Content-Type": "application/octet-stream"}, timeout)
        if not ev.get("attachment", {}).get("url"):
            raise NtfyError(f"上传附件：服务器收下了但没给下载地址，附件功能可能没开（{path.name}）")
        return ev

    def download(self, url: str, dest: Path, max_bytes: int, timeout: float = 60) -> None:
        """只取 url 里的路径，一律向自己配置的服务器要，不去别的主机。"""
        path = urllib.parse.urlsplit(url).path
        if not path.startswith("/file/"):
            raise HubError(f"下载附件：地址不像 ntfy 附件（{url}）")
        step = "下载附件"
        c, r, _ = self._open(step, "GET", path, timeout=timeout)
        try:
            got = 0
            with dest.open("wb") as f:
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > max_bytes:
                        raise HubError(f"{step}：比说好的 {max_bytes} 字节大，已停止")
                    f.write(chunk)
        except (OSError, http.client.HTTPException) as e:
            raise NtfyError(f"{step}：中途断开（{type(e).__name__}: {e}）")
        finally:
            c.close()

    def stream(self, topics: list, since: str, timeout: float) -> "Stream":
        """长连接订阅。since 用 ntfy 的写法（all、unix 秒）。timeout 秒内一个字节都没有就算断。"""
        step = f"订阅 {','.join(topics)}"
        path = f"/{','.join(topics)}/json?" + urllib.parse.urlencode({"since": since})
        return Stream(step, *self._open(step, "GET", path, timeout=timeout))

    def health(self) -> None:
        c, r, _ = self._open("检查服务器", "GET", "/v1/health", timeout=10)
        c.close()

    def poll(self, topic: str) -> None:
        """只看有没有读权限，不关心内容。"""
        c, r, _ = self._open(f"读 {topic}", "GET", f"/{topic}/json?poll=1&since=1s", timeout=10)
        c.close()


class Stream:
    """逐个产出服务器事件（dict）。close() 可以从别的线程调用，会立刻打断正在等的读取。"""

    def __init__(self, step, conn, resp, sock):
        self._step, self._conn, self._resp, self._sock = step, conn, resp, sock

    def __iter__(self):
        while True:
            try:
                line = self._resp.readline()
            except (OSError, http.client.HTTPException, ValueError, AttributeError) as e:  # 后两种：别的线程关了连接
                raise NtfyError(f"{self._step}：连接断了（{type(e).__name__}: {e}）")
            if not line:
                raise NtfyError(f"{self._step}：服务器关了连接")
            if line.strip():
                try:
                    yield json.loads(line)
                except ValueError as e:
                    raise NtfyError(f"{self._step}：服务器发来的不是 JSON（{e}）")

    def close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # 已经断了，目的达到
        self._conn.close()
