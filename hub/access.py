"""对外开放哪些文件夹、谁免审批。没列出的一律不开放。约定见 docs/protocol.md。"""
import fcntl
import json
import os
import re
from pathlib import Path

from . import core
from .core import HubError

LEVELS = ("r", "rw", "rwx")
SYSTEM = ("/Applications", "/Library", "/System", "/bin", "/opt", "/private/etc", "/sbin", "/usr")
# 这些字符在权限规则里有特殊含义，留着会让规则匹配到别的地方
UNSAFE = re.compile(r"[*?\[\]{}()!\\\x00-\x1f]")


def canon(path) -> str:
    """文件夹的真实路径。向系统要，因为 realpath 不管大小写：/users/me/library 也能打开 ~/Library。"""
    try:
        fd = os.open(os.path.expanduser(str(path)), os.O_RDONLY | os.O_DIRECTORY)
    except OSError as e:
        raise HubError(f"查文件夹：打不开 {path}（{e.strerror}），期望是一个存在的文件夹")
    try:
        return fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0").decode()
    finally:
        os.close(fd)


def inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _check(path: str) -> None:
    if UNSAFE.search(path):
        raise HubError(f"开放文件夹：{path} 的路径里有括号、星号之类的特殊字符，权限规则认不准，请先改名")
    home = canon(Path.home())
    banned = [f"{home}/Library", *SYSTEM]
    if core.HOME.is_dir():
        banned.append(canon(core.HOME))
    # 主目录下以点开头的文件夹放的都是钥匙、配置和自启程序
    hidden = inside(path, home) and path[len(home) + 1:].startswith(".")
    if hidden or inside(home, path) or any(inside(path, b) or inside(b, path) for b in banned):
        raise HubError(f"开放文件夹：{path} 不能开放。主目录本身、其中以点开头的文件夹、~/Library、系统目录、本程序的数据目录，以及包含它们的上级目录都不行")


def folders() -> list:
    f = core.HOME / "folders.json"
    if not f.exists():
        return []
    try:
        return json.loads(f.read_text())["folders"]
    except (ValueError, KeyError, TypeError) as e:
        raise HubError(f"读取开放文件夹：{f} 格式不对（{e!r}）")


def _edit(change) -> None:
    """命令行和后台可能同时改，所以加锁；先写临时文件再替换，避免读到半截。"""
    core.HOME.mkdir(parents=True, exist_ok=True)
    with open(core.HOME / "folders.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        items = folders()
        change(items)
        tmp = core.HOME / "folders.json.tmp"
        tmp.write_text(json.dumps({"folders": items}, ensure_ascii=False, indent=2))
        tmp.chmod(0o600)
        tmp.replace(core.HOME / "folders.json")


def _find(items: list, path) -> dict:
    # 文件夹可能已经被删掉，那时按原样比对，否则就关不掉了
    want = canon(path) if os.path.isdir(os.path.expanduser(str(path))) else os.path.abspath(os.path.expanduser(str(path)))
    for it in items:
        if it["path"] == want:
            return it
    raise HubError(f"查开放文件夹：{want} 没有开放，现有 {[i['path'] for i in items]}")


def open_folder(path, rwx: str = "rwx") -> None:
    if rwx not in LEVELS:
        raise HubError(f"开放文件夹：权限「{rwx}」不认识，只能是 {'、'.join(LEVELS)}")
    real = canon(path)
    _check(real)

    def change(items):
        for it in items:
            if it["path"] == real:
                it["rwx"] = rwx
                return
            # 嵌套时外层的权限会盖过内层，干脆不许
            if inside(real, it["path"]) or inside(it["path"], real):
                raise HubError(f"开放文件夹：{real} 和已开放的 {it['path']} 互相包含，先关掉那个")
        items.append({"path": real, "rwx": rwx, "auto": []})
    _edit(change)


def close_folder(path) -> None:
    _edit(lambda items: items.remove(_find(items, path)))


def set_auto(path, who: str, on: bool) -> None:
    def change(items):
        it = _find(items, path)
        it["auto"] = sorted((set(it["auto"]) | {who}) if on else (set(it["auto"]) - {who}))
    _edit(change)


def decide(who: str, folder: str) -> str:
    try:
        real = canon(folder)
        _check(real)  # 开放之后又被换成软链接、或清单被手改过，也在这里拦下
    except HubError as e:
        core.log("access", str(e))
        return "deny"
    for it in folders():
        if inside(real, it["path"]):
            return "auto" if who in it["auto"] else "ask"
    return "deny"
