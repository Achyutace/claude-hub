"""claude-hub 自检。一行一项：✓ 正常、✗ 有问题（附怎么修）、! 提醒。有 ✗ 时退出码为 1。"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True

from hub import core, ntfy  # noqa: E402

DATA = core.HOME
USER_HOME = Path.home()
LABEL = "com.claude-hub.hub"
PROTECTED = ["Desktop", "Documents", "Downloads", "Library/Mobile Documents"]
failed = False


class Warn(Exception):
    """只提醒，不算没通过。"""


def check(item: str, fn, fix: str) -> bool:
    global failed
    try:
        print(f"✓ {item}：{fn()}", flush=True)
        return True
    except Warn as e:
        print(f"! {item}：{e}", flush=True)
    except (core.HubError, OSError, subprocess.SubprocessError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
        failed = True
        print(f"✗ {item}：{e}。怎么修：{fix}", flush=True)
    return False


def need(ok, problem: str) -> None:
    if not ok:
        raise core.HubError(problem)


def python_version() -> str:
    need(sys.version_info >= (3, 9), "版本低于 3.9")
    return "%d.%d.%d" % sys.version_info[:3]


def keygen() -> str:
    need(shutil.which("ssh-keygen"), "找不到 ssh-keygen")
    return "有"


def claude(cfg: dict, *args) -> str:
    """用干净环境运行 claude，只看退出码；返回标准输出。"""
    env = core.claude_env()
    env["PATH"] = os.path.dirname(cfg["claude_bin"]) + ":" + env.get("PATH", "/usr/bin:/bin")  # 和后台程序一致
    r = subprocess.run([cfg["claude_bin"], *args], env=env, capture_output=True, text=True, timeout=60,
                       stdin=subprocess.DEVNULL)
    need(r.returncode == 0, f"运行 claude {' '.join(args)} 失败（退出码 {r.returncode}）")
    return r.stdout.strip()


def login(cfg: dict) -> str:
    if not (DATA / "claude_env.json").is_file():
        claude(cfg, "auth", "status")
        return "已登录"
    # 第三方模型没有登录状态可查，直接问一句
    said = claude(cfg, "-p", "只回复两个字母：OK", "--model", cfg["admin_model"], "--setting-sources", "", "--strict-mcp-config", "--tools", "")
    need("OK" in said.upper(), f"第三方模型答非所问：{said[:80]!r}")
    return "第三方模型能正常回答"


def permissions() -> str:
    for p, mode in ((DATA, 0o700), (DATA / "token", 0o600), (DATA / "keys/id_ed25519", 0o600)):
        got = p.stat().st_mode & 0o777
        need(got == mode, f"{p} 的权限是 {got:o}，应为 {mode:o}")
    return "只有你自己能读"


def pubkey(cfg: dict, roster: dict) -> str:
    mine = (DATA / "keys/id_ed25519.pub").read_text(encoding="utf-8").split()[:2]
    need(mine == core.member(roster, cfg["me"])["pubkey"].split()[:2], "本机的钥匙和名册里登记的不一样")
    return "一致"


def daemon() -> str:
    r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, timeout=30)
    need(r.returncode == 0, "后台程序没有启动")
    db, end = DATA / "hub.db", time.time() + 20  # 刚装完要给它一点启动时间
    while True:
        if db.is_file():
            con = sqlite3.connect(str(db), timeout=5)
            try:
                row = con.execute("SELECT v FROM kv WHERE k='alive'").fetchone()
            except sqlite3.OperationalError:  # 刚启动，表还没建好
                row = None
            finally:
                con.close()
            if row and time.time() - json.loads(row[0]) < 30:
                return "在运行"
        need(time.time() < end, "后台程序启动了但没有响应")
        time.sleep(0.5)


def command() -> str:
    mine = USER_HOME / ".local/bin/hub"
    need(mine.is_file(), "hub 命令没装")
    found = shutil.which("hub")
    need(found, f"终端找不到 hub 命令（{mine.parent} 不在 PATH 里）")
    need(os.path.realpath(found) == os.path.realpath(str(mine)), f"终端里的 hub 是另一个程序：{found}")
    return "能用"


def skill() -> str:
    need((USER_HOME / ".claude/skills/claude-hub/SKILL.md").is_file(), "Claude 里没装 claude-hub 说明")
    return "已装"


def croc() -> str:
    conf = DATA / "croc.json"
    if not conf.is_file():
        raise Warn("没启用，超过 20M 的文件传不了（需要中转服务器设置；缺 croc 就 brew install croc 后运行 install.sh update）")
    path = json.loads(conf.read_text(encoding="utf-8")).get("bin")
    if not path or not os.access(path, os.X_OK):
        raise Warn("找不到 croc 程序，超过 20M 的文件传不了（brew install croc）")
    return "可以传大文件"


def program_path(python: str) -> str:
    """这个 Python 实际运行的程序；在 .app 里就给 .app。"""
    code = ("import ctypes, os; b = ctypes.create_string_buffer(4096); "
            "ctypes.CDLL('/usr/lib/libSystem.B.dylib').proc_pidpath(os.getpid(), b, 4096); print(os.fsdecode(b.value))")
    r = subprocess.run([python, "-c", code], capture_output=True, text=True, timeout=30)
    need(r.returncode == 0 and r.stdout.strip(), f"查不到 {python} 的实际位置")
    p = Path(r.stdout.strip())
    return str(next((d for d in (p, *p.parents) if d.suffix == ".app"), p))


def protected_folders():
    """开放了系统保护的文件夹时返回提醒文字，否则返回 None。"""
    f = DATA / "folders.json"
    roots = [os.path.join(os.path.realpath(str(USER_HOME)), d) for d in PROTECTED]
    hit = [x["path"] for x in json.loads(f.read_text(encoding="utf-8"))["folders"]
           if any(os.path.realpath(x["path"]) == r or os.path.realpath(x["path"]).startswith(r + "/") for r in roots)]
    if not hit:
        return None
    program = program_path(core.load_config()["python"])
    return (f"你开放了 {'、'.join(hit)}，后台程序要有权限才读得了。已经给过下面这个程序权限的，不用再做；没给过的，请打开「系统设置 → 隐私与安全性 → 完全磁盘访问权限」，"
            f"点 +，按 ⌘⇧G 粘贴 {program} 并打开开关，然后运行 install.sh update 重启。"
            "注意：这样所有用这个 Python 跑的后台程序都能读你的磁盘。")


def folders() -> str:
    text = protected_folders()
    if text:
        raise Warn(text)
    return "不需要额外授权"


def main() -> int:
    update = "运行 install.sh update"
    check("Python", python_version, "更新 macOS 或命令行工具")
    check("ssh-keygen", keygen, "检查系统环境")
    loaded = {}

    def settings() -> str:
        loaded["cfg"], loaded["roster"] = core.load_config(), core.load_roster()
        return f"你是 {loaded['cfg']['me']}，成员 {'、'.join(m['name'] for m in loaded['roster']['members'])}"

    if check("配置和名册", settings, "还没装就运行 install.sh init 或 join"):
        cfg, roster = loaded["cfg"], loaded["roster"]
        check("claude", lambda: claude(cfg, "--version"), "重装 Claude Code，或改配置里的 claude_bin")
        check("claude 登录", lambda: login(cfg), "用官方账号的，在终端运行 claude auth login；接第三方模型的，"
              "先确认那个 Claude 自己能正常对话，再让它运行 install.sh update")
        check("文件权限", permissions, f"chmod 700 '{DATA}'；chmod 600 '{DATA}/token' '{DATA}/keys/id_ed25519'")
        check("钥匙", lambda: pubkey(cfg, roster), "让大家重新登记你的公钥，或重装")

        def health() -> str:
            ntfy.Client.from_config(cfg).health()
            return "正常"

        def channels() -> str:
            c = ntfy.Client.from_config(cfg)
            c.poll(core.member(roster, cfg["me"])["inbox_topic"])
            c.poll(roster["beat_topic"])
            return "能读自己的收件频道和心跳频道"

        check("服务器", health, "检查网络和服务器地址")
        check("通行口令", channels, "找服务器管理员确认口令和频道权限")
    check("后台程序", daemon, f"{update}；还不行就看 {DATA}/logs/hub.log")
    check("hub 命令", command, "把 ~/.local/bin 加到 PATH 最前面后重开终端")
    check("Claude 说明（skill）", skill, update)
    check("大文件传输", croc, update)
    if (DATA / "folders.json").is_file():
        check("桌面等受保护的文件夹", folders, f"检查 {DATA}/folders.json")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
