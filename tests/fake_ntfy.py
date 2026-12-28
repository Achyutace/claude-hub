"""本机假 ntfy 服务器，只监听 127.0.0.1。行为照 ntfy 2.32 的文档：发布、json 长连接、since 续收、附件、按 token 的频道权限。

用法（测试里）：
    from tests.fake_ntfy import FakeNtfy
    s = FakeNtfy(acl={"tk_a": {"in-a": "ro", "in-b": "wo", "beat": "rw"}}).start()   # 不给 acl = 任何 Bearer token 都能读写
    s.url                    # http://127.0.0.1:端口
    s.stop(); s.start()      # 断网再恢复：端口不变，缓存的消息和附件还在
    s.fail(3, 500)           # 接下来 3 次发布回 500
    s.published              # 收下的所有事件，按先后
命令行：/usr/bin/python3 tests/fake_ntfy.py --port 2586 [--acl acl.json]，能接受连接后往标准输出打一行 ready。
"""
import argparse
import json
import queue
import re
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOPIC = re.compile(r"^[-_A-Za-z0-9]{1,64}$")
MAX_BODY = 4096
MAX_FILE = 20 * 1024 * 1024
UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


class FakeNtfy:
    def __init__(self, acl=None, port=0, keepalive=45.0, cache_sec=48 * 3600):
        self.acl, self.port, self.keepalive, self.cache_sec = acl, port, keepalive, cache_sec
        self.published = []        # 全部收下的事件（含不缓存的）
        self.files = {}            # 编号 → bytes
        self._cache, self._subs, self._socks = [], [], set()
        self._lock = threading.Lock()
        self._fails = []
        self._http = None

    # ---------- 起停 ----------
    def start(self) -> "FakeNtfy":
        fake = self

        class H(_Handler):
            server_ref = fake

        class S(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._http = S(("127.0.0.1", self.port), H)
        self.port = self._http.server_address[1]
        threading.Thread(target=self._http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        return self

    def stop(self) -> None:
        """像断网一样：不再接受连接，已有的长连接全部掐掉。缓存留着。"""
        self._http.shutdown()
        self._http.server_close()
        with self._lock:
            subs, self._subs = self._subs, []
            socks = list(self._socks)
        for _, q in subs:
            q.put(None)
        for s in socks:
            try:
                s.shutdown(2)
            except OSError:
                pass

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.stop()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    # ---------- 测试用的开关 ----------
    def fail(self, times: int, status: int = 500) -> None:
        with self._lock:
            self._fails += [status] * times

    def subscribers(self) -> int:
        with self._lock:
            return len(self._subs)

    def forget(self) -> None:
        """清空缓存和附件，相当于过了 48 小时。"""
        with self._lock:
            self._cache, self.files = [], {}

    def inject(self, topic: str, message: str) -> dict:
        """绕过权限直接往频道塞一条，测坏消息用。"""
        return self._add(topic, {"message": message}, cache=True)

    # ---------- 内部 ----------
    def _allowed(self, token, topic: str, want: str) -> bool:
        if self.acl is None:
            return token is not None
        return want in {"rw": "rw", "ro": "r", "wo": "w"}.get(self.acl.get(token, {}).get(topic, ""), "")

    def _add(self, topic: str, extra: dict, cache: bool) -> dict:
        now = int(time.time())
        ev = {"id": secrets.token_urlsafe(9)[:12], "time": now, "expires": now + self.cache_sec, "event": "message",
              "topic": topic, **extra}
        with self._lock:
            self.published.append(ev)
            if cache:
                self._cache.append(ev)
            else:
                ev.pop("expires")
            for topics, q in self._subs:
                if topic in topics:
                    q.put(ev)
        return ev

    def _since(self, topics: list, since: str) -> list:
        """调用方已持锁。"""
        now = time.time()
        old = [e for e in self._cache if e["topic"] in topics and e["expires"] > now]
        if since in ("", "none"):
            return []
        if since == "all":
            return old
        if since == "latest":
            return old[-1:]
        if since.isdigit():
            return [e for e in old if e["time"] >= int(since)]
        m = re.fullmatch(r"(\d+)([smhd])", since)
        if m:
            return [e for e in old if e["time"] >= now - int(m[1]) * UNIT[m[2]]]
        ids = [e["id"] for e in old]
        return old[ids.index(since) + 1:] if since in ids else old


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_ref = None

    def log_message(self, *_):
        pass

    def setup(self):
        super().setup()
        with self.server_ref._lock:
            self.server_ref._socks.add(self.connection)

    def finish(self):
        with self.server_ref._lock:
            self.server_ref._socks.discard(self.connection)
        try:
            super().finish()
        except OSError:
            pass

    def handle(self):
        try:
            super().handle()
        except OSError:
            pass  # 对方断开，或者 stop() 掐了连接

    # ---------- 回应 ----------
    def _json(self, status: int, obj: dict) -> None:
        b = (json.dumps(obj, ensure_ascii=False) + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _error(self, status: int, text: str) -> None:
        self.close_connection = True  # 请求正文可能还没读完
        self._json(status, {"code": status * 100 + 1, "http": status, "error": text})

    def _token(self):
        a = self.headers.get("Authorization", "")
        return a[7:].strip() if a.startswith("Bearer ") else None

    def _check(self, topic: str, want: str) -> bool:
        f, token = self.server_ref, self._token()
        if not TOPIC.match(topic):
            self._error(404, "page not found")
        elif f.acl is not None and token is not None and token not in f.acl:
            self._error(401, "unauthorized")
        elif not f._allowed(token, topic, want):
            self._error(403, "forbidden")
        else:
            return True
        return False

    # ---------- 发布 ----------
    def do_POST(self):
        f, topic = self.server_ref, urllib.parse.urlsplit(self.path).path.strip("/")
        if not self._check(topic, "w"):
            return
        with f._lock:
            bad = f._fails.pop(0) if f._fails else None
        if bad:
            return self._error(bad, "injected failure")
        n = int(self.headers.get("Content-Length", 0))
        if n > MAX_FILE:
            return self._error(413, "attachment too large")
        body = self.rfile.read(n)
        if len(body) < n:
            return
        extra, name = {}, self.headers.get("Filename")
        if self.headers.get("Title"):
            extra["title"] = self.headers["Title"]
        if self.headers.get("Tags"):
            extra["tags"] = [t.strip() for t in self.headers["Tags"].split(",")]
        if name or n > MAX_BODY:
            name = name or "attachment.txt"
            fid = secrets.token_hex(6)
            ext = "." + name.rsplit(".", 1)[1] if "." in name else ""
            with f._lock:
                f.files[fid + ext] = body
            extra["message"] = self.headers.get("Message") or f"You received a file: {name}"
            extra["attachment"] = {"name": name, "type": "application/octet-stream", "size": n,
                                   "expires": int(time.time()) + f.cache_sec, "url": f"{f.url}/file/{fid}{ext}"}
        else:
            extra["message"] = body.decode("utf-8", "replace") or "triggered"
        self._json(200, f._add(topic, extra, cache=self.headers.get("Cache", "").lower() not in ("no", "none", "0")))

    do_PUT = do_POST

    # ---------- 订阅、下载 ----------
    def do_GET(self):
        f, u = self.server_ref, urllib.parse.urlsplit(self.path)
        if u.path == "/v1/health":
            return self._json(200, {"healthy": True})
        if u.path.startswith("/file/"):
            with f._lock:
                data = f.files.get(u.path[6:])
            if data is None:
                return self._error(404, "page not found")
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        m = re.fullmatch(r"/([^/]+)/json", u.path)
        if not m:
            return self._error(404, "page not found")
        topics, q = m[1].split(","), urllib.parse.parse_qs(u.query)
        for t in topics:
            if not self._check(t, "r"):
                return
        poll, since = q.get("poll", ["0"])[0] in ("1", "true", "yes"), q.get("since", [""])[0]
        if poll:
            since = since or "all"
        box = queue.Queue()
        with f._lock:  # 登记订阅和取旧消息在同一把锁里，中间不会漏
            old = f._since(topics, since)
            if not poll:
                f._subs.append((topics, box))
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            if not poll:
                self._line({"id": secrets.token_urlsafe(9)[:12], "time": int(time.time()), "event": "open",
                            "topic": ",".join(topics)})
            for e in old:
                self._line(e)
            while not poll:
                try:
                    e = box.get(timeout=f.keepalive)
                except queue.Empty:
                    e = {"id": secrets.token_urlsafe(9)[:12], "time": int(time.time()), "event": "keepalive",
                         "topic": ",".join(topics)}
                if e is None:
                    self.close_connection = True
                    return
                self._line(e)
            self.wfile.write(b"0\r\n\r\n")
        finally:
            with f._lock:
                f._subs = [s for s in f._subs if s[1] is not box]

    def _line(self, obj: dict) -> None:
        b = (json.dumps(obj, ensure_ascii=False) + "\n").encode()
        self.wfile.write(b"%x\r\n%s\r\n" % (len(b), b))
        self.wfile.flush()


def main() -> None:
    ap = argparse.ArgumentParser(description="本机假 ntfy 服务器")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--acl", help='JSON 文件：{"token": {"频道": "rw|ro|wo"}}')
    a = ap.parse_args()
    s = FakeNtfy(acl=json.load(open(a.acl)) if a.acl else None, port=a.port).start()
    print("ready", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        s.stop()


if __name__ == "__main__":
    main()
