"""附件的存取。20M 以内走 ntfy 附件，更大的走 croc 点对点（发送端挂在后台等对方来取）。

接口见 docs/protocol.md 的「hub/files.py」。新传输方式 = 写一对「存、取」函数，登记到 CARRIERS。
"""
import hashlib
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

from . import core, ntfy
from .core import HubError

STALL_SEC = 120          # croc 接收：这么久收到的字节没增长就放弃
KILL_GRACE_SEC = 3       # SIGTERM 之后等多久再 SIGKILL
PARK_SEC = 48 * 3600     # croc 发送端最多等对方多久
RETRY_SEC = 10
NAME_BYTES = 200


# ---------- 对外接口 ----------
def put(path: Path, to: str) -> dict:
    """把文件交给传输方式，返回可放进签名消息的引用。"""
    path = Path(os.path.abspath(path))
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise HubError(f"发文件：{path} 不是普通文件（不收软链接和目录）")
        size, digest = _digest(path)
    except OSError as e:
        raise HubError(f"发文件：读不了 {path}（{e}）")
    via = "ntfy" if size <= ntfy.MAX_FILE else "croc"
    ref = {"via": via, "name": path.name, "size": size, "sha256": digest}
    ref.update(CARRIERS[via][0](path, to, dict(ref)))
    return ref


def get(ref: dict, dest_dir: Path) -> Path:
    """按引用取回文件，核对无误后放进 dest_dir，返回最终路径。"""
    _need(ref, via=str, name=str, size=int, sha256=str)
    if ref["via"] not in CARRIERS:
        raise HubError(f"取文件：不认识的传输方式 {ref['via']!r}，本机只会 {sorted(CARRIERS)}，两边程序版本可能不一致")
    if ref["size"] < 0 or not re.fullmatch(r"[0-9a-f]{64}", ref["sha256"]):
        raise HubError("取文件：引用里的 size 应为非负整数，sha256 应为 64 位小写十六进制")
    dest_dir = Path(dest_dir)
    name = _safe_name(ref["name"])
    tmp = None
    try:
        if not dest_dir.is_dir():
            dest_dir.mkdir(parents=True, mode=0o700)
            dest_dir.chmod(0o700)
        fd, tmpname = tempfile.mkstemp(prefix=".part-", dir=str(dest_dir))
        os.close(fd)
        tmp = Path(tmpname)
        CARRIERS[ref["via"]][1](ref, tmp)
        size, digest = _digest(tmp)
        if size != ref["size"]:
            raise HubError(f"取文件：{name} 大小不对，收到 {size} 字节，应为 {ref['size']} 字节")
        if digest != ref["sha256"]:
            raise HubError(f"取文件：{name} 的 sha256 不对，收到 {digest}，应为 {ref['sha256']}")
        tmp.chmod(0o600)
        return _place(tmp, dest_dir, name)
    except OSError as e:
        raise HubError(f"取文件：把 {name} 写到 {dest_dir} 失败（{e}）")
    finally:
        if tmp and tmp.exists():
            tmp.unlink()


# ---------- 公共小件 ----------
def _digest(path: Path):
    h, size = hashlib.sha256(), 0
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return size, h.hexdigest()


def _need(ref, **fields) -> None:
    if not isinstance(ref, dict):
        raise HubError(f"取文件：引用应为字典，实际是 {type(ref).__name__}")
    for k, t in fields.items():
        if type(ref.get(k)) is not t:
            raise HubError(f"取文件：引用的字段 {k} 缺失或类型不对，应为 {t.__name__}")


def _safe_name(name: str) -> str:
    name = re.split(r"[/\\]", name)[-1]
    name = "".join(c for c in name if unicodedata.category(c) not in ("Cc", "Cs"))
    if name in ("", ".", ".."):
        return "file"
    return "_" + name if name.startswith(".") else name


def _numbered(name: str, n: int) -> str:
    """第 n 个重名文件的名字，总长不超过 NAME_BYTES 字节，扩展名保留。"""
    stem, ext = os.path.splitext(name)
    if len(ext.encode()) > NAME_BYTES // 2:  # 长成这样的不算扩展名
        stem, ext = name, ""
    tail = (f" ({n})" if n > 1 else "") + ext
    return stem.encode()[:NAME_BYTES - len(tail.encode())].decode("utf-8", "ignore") + tail


def _place(tmp: Path, dest_dir: Path, name: str) -> Path:
    n = 1
    while True:
        dest = dest_dir / _numbered(name, n)
        try:
            os.link(tmp, dest)  # 目标已存在会失败，不会覆盖别人
            return dest
        except FileExistsError:
            n += 1


# ---------- ntfy ----------
def _ntfy_put(path: Path, to: str, base_ref: dict) -> dict:
    cfg, roster = core.load_config(), core.load_roster()
    topic = core.member(roster, to)["inbox_topic"]
    # 标签 hub-file：bus 靠它忽略这种事件
    return {"url": ntfy.Client.from_config(cfg).attach(topic, path, "hub-file")["attachment"]["url"]}


def _ntfy_get(ref: dict, tmp_path: Path) -> None:
    _need(ref, url=str)
    client = ntfy.Client.from_config(core.load_config())
    try:
        client.download(ref["url"], tmp_path, ref["size"])
    except ntfy.NtfyError as e:
        if e.status == 404:
            raise HubError(f"下载附件 {ref['name']}：附件已过期或不存在，请对方重发")
        raise


# ---------- croc ----------
def _croc_config() -> dict:
    p = core.HOME / "croc.json"
    if not p.is_file():
        raise HubError(f"croc 传输：超过 20M 的文件需要先配置 croc.json（没找到 {p}）")
    try:
        cfg = json.loads(p.read_text())
    except ValueError as e:
        raise HubError(f"croc 传输：{p} 不是合法 JSON（{e}）")
    for k in ("bin", "relay", "relay_pass"):
        if not isinstance(cfg, dict) or not isinstance(cfg.get(k), str) or not cfg[k]:
            raise HubError(f"croc 传输：{p} 缺少字符串字段 {k}")
    if not (os.path.isabs(cfg["bin"]) and os.access(cfg["bin"], os.X_OK)):
        raise HubError(f"croc 传输：{p} 的 bin 应为可执行文件的绝对路径，实际是 {cfg['bin']}")
    return cfg


def _croc_env(cfg: dict, code: str) -> dict:
    # 口令和中继密码只走环境变量，命令行上出现会被同机用户看到（CVE-2023-43621）
    return dict(os.environ, CROC_SECRET=code, CROC_PASS=cfg["relay_pass"])


def _scrub(text: str, *secret: str) -> str:
    """croc 会把口令和中继密码打印出来，含它们的行整行丢掉。"""
    return "\n".join(s.strip() for s in re.split(r"[\r\n]+", text) if s.strip() and not any(x in s for x in secret))


def _croc_put(path: Path, to: str, base_ref: dict) -> dict:
    _croc_config()  # 配置不对要在这里就报出来，后台进程里的错主人看不到
    code = f"{secrets.randbelow(10000):04d}-{secrets.token_hex(16)}"  # 前 4 个字符用来选房间
    home = Path(core.HOME).resolve()
    outgoing, logs = home / "files" / "outgoing", home / "logs"
    pkg_root = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ, CLAUDE_HUB_HOME=str(home),
               PYTHONPATH=os.pathsep.join(filter(None, [pkg_root, os.environ.get("PYTHONPATH")])))
    params = outgoing / f"{secrets.token_hex(8)}.json"
    try:
        outgoing.mkdir(parents=True, exist_ok=True, mode=0o700)
        logs.mkdir(parents=True, exist_ok=True, mode=0o700)
        with os.fdopen(os.open(params, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump({"path": str(path), "code": code, "deadline": time.time() + PARK_SEC}, f)
        with os.fdopen(os.open(logs / "croc.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as log:
            child = subprocess.Popen([sys.executable, "-m", "hub.files", "park", str(params)], cwd=pkg_root, env=env,
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        threading.Thread(target=child.wait, daemon=True).start()  # 常驻进程里调用时，别留僵尸进程
    except OSError as e:
        if params.exists():
            params.unlink()
        raise HubError(f"croc 传输：起后台发送端失败（{e}）")
    return {"code": code}


def park(params: Path) -> None:
    """后台发送端：反复运行 croc send，直到对方取走或到期。"""
    job = json.loads(params.read_text())
    cfg, path, code = _croc_config(), Path(job["path"]), job["code"]
    cmd = [cfg["bin"], "--yes", "--ignore-stdin", "--disable-clipboard", "--relay", cfg["relay"],
           "send", "--transport", "relay", str(path)]  # 默认的 auto 会绕到公共 DERP 服务器
    core.log("croc", f"等对方接收 {path.name}")
    while time.time() < job["deadline"]:
        if not path.is_file():
            params.unlink()
            raise HubError(f"croc 发送：源文件 {path} 已不存在，放弃")
        p = subprocess.Popen(cmd, env=_croc_env(cfg, code), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            try:
                out = p.communicate(timeout=max(0, job["deadline"] - time.time()))[0]
            except subprocess.TimeoutExpired:
                p.kill()
                out = p.communicate()[0]
        finally:
            if p.poll() is None:  # 本进程被要求退出时，不能把 croc 留下
                p.kill()
                p.wait()
        text = _scrub(out.decode("utf-8", "replace"), code.split("-", 1)[1], cfg["relay_pass"])
        if text:
            print(text, flush=True)
        if p.returncode == 0:
            core.log("croc", f"{path.name} 发送成功")
            break
        left = job["deadline"] - time.time()
        if left > 0:
            core.log("croc", f"{path.name} 没发成（croc 退出码 {p.returncode}），{RETRY_SEC} 秒后重试")
            time.sleep(min(RETRY_SEC, left))
    else:
        core.log("croc", f"{path.name} 等了 {PARK_SEC // 3600} 小时没人取走，放弃")
    params.unlink()


def _received_bytes(folder: str) -> int:
    # 按实际占用的磁盘块算：croc 会先把文件撑到完整大小，看文件长度看不出进度
    total = 0
    for root, _, names in os.walk(folder):
        for n in names:
            try:
                total += os.lstat(os.path.join(root, n)).st_blocks * 512
            except FileNotFoundError:
                pass  # croc 刚好删掉了它的临时文件
    return total


def _croc_get(ref: dict, tmp_path: Path) -> None:
    _need(ref, code=str)
    cfg, code = _croc_config(), ref["code"]
    step = f"croc 接收 {ref['name']!r}"
    with tempfile.TemporaryDirectory(prefix=".croc-", dir=str(tmp_path.parent)) as d, tempfile.TemporaryFile() as out:
        p = subprocess.Popen([cfg["bin"], "--yes", "--overwrite", "--ignore-stdin", "--relay", cfg["relay"], "--out", d],
                             cwd=d, env=_croc_env(cfg, code), stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        try:
            best, since = 0, time.monotonic()
            while p.poll() is None:
                got = _received_bytes(d)
                if got > best:
                    best, since = got, time.monotonic()
                elif time.monotonic() - since > STALL_SEC:
                    raise HubError(f"{step}：{STALL_SEC} 秒没有收到新数据，对方没在线或中继不通")
                time.sleep(0.2)
        finally:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(KILL_GRACE_SEC)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
        files = list(Path(d).iterdir())
        if p.returncode != 0 or len(files) != 1 or not stat.S_ISREG(files[0].lstat().st_mode):
            out.seek(0)
            tail = _scrub(out.read().decode("utf-8", "replace"), code, cfg["relay_pass"])[-300:]
            raise HubError(f"{step}：croc 退出码 {p.returncode}，收到 {len(files)} 项，应为 1 个普通文件"
                           f"（对方没在线或中继不通？）croc 输出：{tail}")
        os.replace(files[0], tmp_path)


CARRIERS = {"ntfy": (_ntfy_put, _ntfy_get), "croc": (_croc_put, _croc_get)}


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] != "park":
        sys.exit("用法：python -m hub.files park <参数文件>")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("croc 发送端被终止"))
    try:
        park(Path(sys.argv[2]))
    except HubError as e:
        core.log("croc", str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
