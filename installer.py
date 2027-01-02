"""claude-hub 安装程序：init / invite / join / register / remove / update / auto-update / uninstall。一般通过 install.sh 运行。"""
import argparse
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.dont_write_bytecode = True  # 不在源码目录里留缓存

SRC = Path(__file__).resolve().parent
USER_HOME = Path.home()
APP = USER_HOME / ".local/share/claude-hub"
DATA = Path(os.environ.get("CLAUDE_HUB_HOME") or USER_HOME / ".claude-hub").expanduser().absolute()
CMD = USER_HOME / ".local/bin/hub"
SKILL = USER_HOME / ".claude/skills/claude-hub"
LABEL = "com.claude-hub.hub"
PLIST = USER_HOME / "Library/LaunchAgents" / (LABEL + ".plist")
UPDATE_LABEL = "com.claude-hub.update"   # 每天自动更新的定时任务，hub/main.py 也用这个名字
UPDATE_PLIST = USER_HOME / "Library/LaunchAgents" / (UPDATE_LABEL + ".plist")
UPDATE_AT = {"Hour": 5, "Minute": 0}     # 那时睡着的电脑，醒来后补跑
CLONE = USER_HOME / ".local/share/claude-hub-src"  # 自动更新自己用的一份源码，不碰主人下载的那份
RETRY_SEC, BUSY_SEC, BUSY_TRIES = 60, 60, 180
MARK = ".claude-hub-app"                 # 目录里有它，才认作是我们装的、可以删
CMD_MARK = "# claude-hub-command"        # hub 命令里的标记行
BEAT_TOPIC = "hub-beat"                  # 频道名规则和 server/setup.sh 一致
DEFAULTS = {
    "python": "/usr/bin/python3",         # 后台程序用哪个 Python；update --python 可换
    "admin_model": "sonnet", "super_model": "opus", "worker_model": "sonnet",
    "approval_cmd": ["/usr/bin/python3", str(APP / "approvers/dialog.py")],
    "approval_timeout_sec": 1800, "heartbeat_sec": 60, "stepdown_sec": 120, "takeover_sec": 180,
    "patrol_sec": 600, "resend_sec": 3600, "task_timeout_sec": 3600, "resident_max_turns": 200,
    "worker_network_allow": [], "worker_extra_read": [],
    "update_repo": "https://github.com/Achyutace/claude-hub.git",  # 自动更新从哪里拿；改成空就不自动更新
}
HUB_MODULES = "__init__ core sign origin bus ntfy files access gate run resident admin lease super cli main roster talks".split()
MIN_CLAUDE = (2, 1, 358)                 # 文件夹隔离是在这个版本上实测的，更旧的可能不认那些设置
# 接第三方模型（如 DeepSeek）时要带给后台的设置
MODEL_VARS = re.compile(r"ANTHROPIC_[A-Z0-9_]+|API_TIMEOUT_MS|HTTPS?_PROXY|NO_PROXY|"
                        r"CLAUDE_CODE_(SUBAGENT_MODEL|EFFORT_LEVEL|AUTO_COMPACT_WINDOW|MAX_OUTPUT_TOKENS|DISABLE_[A-Z_]+)")
APP_ITEMS = ["hub", "approvers", "prompts", "skill", "install.sh", "installer.py", "doctor.py"]


class Fail(Exception):
    """预期内的失败：写清哪一步、遇到什么、该怎么办。"""


# ---------- 读写小工具 ----------
def read_json(path: Path, step: str) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Fail(f"{step}：读不了 {path}（{e}）。请确认文件存在且内容完整。")
    if not isinstance(d, dict):
        raise Fail(f"{step}：{path} 的内容格式不对。")
    return d


def write(path: Path, text: str, mode: int = 0o600) -> None:
    """先写临时文件再改名，不会留下写了一半的文件。"""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, str(path))


def write_json(path: Path, obj: dict) -> None:
    write(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def read_token(path: str) -> str:
    try:
        token = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except (OSError, ValueError) as e:
        raise Fail(f"读取通行口令：读不了 {path}（{type(e).__name__}）。请检查 --token-file 指的文件。")
    check_token(token)
    return token


def check_token(token) -> None:
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
        raise Fail("读取通行口令：口令是空的，或含空格、换行、中文。文件里应该只有一行口令。")


def check_names(name, aliases, members: list) -> None:
    """名字和别名：格式合法，且不和现有成员撞。"""
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9-]{1,20}", name):
        raise Fail(f"检查名字：「{name}」不行。名字只能用小写英文字母、数字和短横线，最多 20 个。")
    if not isinstance(aliases, list) or not all(isinstance(a, str) and re.fullmatch(r"\S+", a) for a in aliases):
        raise Fail("检查别名：别名可以用中文，但不能为空，不能带空格或换行。")
    mine = [name, *aliases]
    taken = {x for m in members for x in (m["name"], *m["aliases"])}
    clash = sorted({x for x in mine if x in taken or mine.count(x) > 1})
    if clash:
        raise Fail(f"检查名字：{'、'.join(clash)} 重复了（和现有成员撞，或自己写了两遍）。换一个再试。")


def new_member(name: str, aliases: list, pubkey: str) -> dict:
    return {"name": name, "aliases": aliases, "pubkey": pubkey, "inbox_topic": f"hub-in-{name}",
            "since": round(time.time())}  # 加入时间，决定接任顺序


def installed() -> dict:
    if not (DATA / "config.json").is_file():
        raise Fail(f"检查安装：这台电脑还没装好（没有 {DATA / 'config.json'}）。请先运行 install.sh init 或 join。")
    return read_json(DATA / "config.json", "读取配置")


# ---------- 装之前的检查 ----------
def check_sources() -> None:
    need = [f"hub/{m}.py" for m in HUB_MODULES] + ["approvers/dialog.py", "skill/SKILL.md",
                                                     "install.sh", "installer.py", "doctor.py"]
    missing = [f for f in need if not (SRC / f).is_file()]
    if not list((SRC / "prompts").glob("*.md")):
        missing.append("prompts/ 里的说明文件")
    if missing:
        raise Fail(f"检查程序文件：{SRC} 里缺少 {'、'.join(missing)}。请拿一份完整的程序再装。")


def check_ours() -> None:
    """要覆盖或删除的东西，已经存在就必须是我们自己装的。"""
    for d in (APP, SKILL):
        if d.is_symlink() or (d.exists() and not (d / MARK).is_file()):
            raise Fail(f"检查安装位置：{d} 已经存在，但不像是 claude-hub 装的，不敢动它。请自己挪走后重试。")
    if CMD.is_symlink() or (CMD.exists() and CMD_MARK.encode() not in CMD.read_bytes()):
        raise Fail(f"检查安装位置：{CMD} 是别的程序的命令，不敢覆盖或删除。请自己改名或挪走后重试。")


def find_claude() -> str:
    found = shutil.which("claude")
    if not found:
        shell = os.environ.get("SHELL") or "/bin/zsh"
        try:
            out = subprocess.run([shell, "-lc", "command -v claude"], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError) as e:
            raise Fail(f"查找 claude：运行 {shell} 失败（{e}）。")
        lines = [x for x in out.splitlines() if x.startswith("/") and os.access(x, os.X_OK)]
        found = lines[-1] if lines else None
    if not found:
        raise Fail("查找 claude：这台电脑上找不到 claude 命令。请先按 https://code.claude.com/docs 装好 Claude Code "
                   "并登录，确认在终端里输入 claude 能打开，再重新运行。")
    return os.path.abspath(found)  # 故意不解析软链接：升级后软链接仍然指向新版本


def check_version(claude: str) -> None:
    try:
        said = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=60).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        raise Fail(f"检查 claude 版本：运行 {claude} 失败（{e}）。")
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", said)
    if not m or tuple(map(int, m.groups())) < MIN_CLAUDE:
        want = ".".join(map(str, MIN_CLAUDE))
        raise Fail(f"检查 claude 版本：现在是「{said[:60]}」，至少要 {want}，否则关不住别人派来的任务。请运行 claude update 后重试。")


def check_python(python: str) -> None:
    if not os.path.isabs(python) or not os.access(python, os.X_OK):
        raise Fail(f"检查 Python：{python} 不是能运行的程序的完整路径。请运行 install.sh update --python <完整路径> 换一个。")
    try:
        r = subprocess.run([python, "-c", "import sys; sys.exit(sys.version_info < (3, 9))"], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise Fail(f"检查 Python：运行 {python} 失败（{e}）。")
    if r.returncode:
        raise Fail(f"检查 Python：{python} 不能正常运行，或版本低于 3.9。请运行 install.sh update --python <完整路径> 换一个。")


def shell_env() -> dict:
    """用户平时开终端时的环境变量（写在 .zshrc 之类文件里的）。"""
    shell = os.environ.get("SHELL") or "/bin/zsh"
    code = "import json, os; print('@@' + json.dumps(dict(os.environ)))"
    try:
        out = subprocess.run([shell, "-ilc", f"/usr/bin/python3 -c {shlex.quote(code)}"], capture_output=True, text=True,
                             timeout=30, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError) as e:
        raise Fail(f"读取终端环境：运行 {shell} 失败（{e}）。")
    lines = [x for x in out.splitlines() if x.startswith("@@")]
    if not lines:
        raise Fail(f"读取终端环境：{shell} 没有给出结果。请检查终端的启动文件（如 ~/.zshrc）有没有报错。")
    return json.loads(lines[-1][2:])


def find_model_env() -> dict:
    """本机的 Claude 接的是第三方模型时，返回要带给后台的设置；用官方账号的返回空。"""
    f = USER_HOME / ".claude/settings.json"
    conf = read_json(f, "读取 Claude 设置") if f.is_file() else {}
    found = {}
    # 后面的盖过前面的，和 Claude 自己的先后一致：设置文件最大
    for env in (shell_env(), dict(os.environ), conf.get("env") or {}):
        found.update({k: str(v) for k, v in env.items() if MODEL_VARS.fullmatch(k) and str(v)})
    base = found.get("ANTHROPIC_BASE_URL", "")
    if not base or re.match(r"https://api\.anthropic\.com(/|$)", base):
        return {}  # 官方地址：走登录的账号。这时即使环境里有 API 密钥也不带，免得改成按量计费
    if not (found.get("ANTHROPIC_AUTH_TOKEN") or found.get("ANTHROPIC_API_KEY")):
        raise Fail(f"读取第三方模型设置：地址是 {base}，但没找到密钥（ANTHROPIC_AUTH_TOKEN 或 ANTHROPIC_API_KEY）。"
                   "请在平时用的那个 Claude 里运行本命令，或把这两项写进 ~/.claude/settings.json 的 env 里。")
    return found


def save_model_env(env: dict) -> None:
    if env:
        write_json(DATA / "claude_env.json", env)
        print(f"本机的 Claude 接的是第三方模型（{env['ANTHROPIC_BASE_URL']}），后台会用同样的设置。"
              f"密钥只存在本机 {DATA / 'claude_env.json'}。")


def check_fresh() -> str:
    """首次安装前的全部检查，通过了才开始写东西。返回 claude 的位置。"""
    check_sources()
    check_ours()
    if not shutil.which("ssh-keygen"):
        raise Fail("检查工具：找不到 ssh-keygen（macOS 自带的工具）。请检查系统环境。")
    claude = find_claude()
    check_version(claude)
    if (DATA / "config.json").exists():
        raise Fail(f"检查数据目录：{DATA} 里已经有配置，说明装过了。要更新程序请运行 install.sh update。")
    if (DATA / "keys/id_ed25519").exists():
        raise Fail(f"检查数据目录：{DATA / 'keys'} 里有上次没装完留下的钥匙。确认不需要后删掉 keys 目录再重试。")
    return claude


# ---------- 安装各部分 ----------
def replace_dir(dest: Path, fill) -> None:
    """在旁边的临时目录里备好，再整个换过去。调用前须过 check_ours()。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=str(dest.parent), prefix=f".{dest.name}-"))
    try:
        new = work / "new"
        new.mkdir()
        fill(new)
        (new / MARK).write_text("claude-hub 安装的目录，卸载和更新时会整个删掉。\n", encoding="utf-8")
        if dest.exists():
            os.rename(dest, work / "old")
        os.rename(new, dest)
    finally:
        shutil.rmtree(work)  # 只删本函数刚建的临时目录


def fill_app(to: Path) -> None:
    skip = shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".DS_Store")
    for item in APP_ITEMS:
        if (SRC / item).is_dir():
            shutil.copytree(SRC / item, to / item, ignore=skip)
        else:
            shutil.copy2(SRC / item, to / item)
    version = git_version(SRC)
    if version:
        (to / "VERSION").write_text(json.dumps(version), encoding="utf-8")


def git(where: Path, *args, env=None) -> str:
    try:
        r = subprocess.run(["git", "-C", str(where), *args], capture_output=True, text=True, timeout=300, env=env)
    except (OSError, subprocess.SubprocessError) as e:
        raise Fail(f"运行 git {args[0]}：失败（{e}）。")
    if r.returncode:
        raise Fail(f"运行 git {args[0]}：{(r.stderr.strip().splitlines() or ['没有说原因'])[-1]}")
    return r.stdout.strip()


def git_version(src: Path):
    """[提交时间, 提交编号]；不是用 git 下载的返回 None。"""
    if not (src / ".git").exists():
        return None
    ts, commit = git(src, "log", "-1", "--format=%ct %H").split()
    return [int(ts), commit]


def app_version():
    f = APP / "VERSION"
    return json.loads(f.read_text(encoding="utf-8")) if f.is_file() else None


def install_command() -> None:
    CMD.parent.mkdir(parents=True, exist_ok=True)
    write(CMD, f"""#!/bin/sh
{CMD_MARK}（claude-hub 安装程序生成，请勿手改）
export PYTHONPATH={shlex.quote(str(APP))}
[ -n "${{CLAUDE_HUB_HOME:-}}" ] || export CLAUDE_HUB_HOME={shlex.quote(str(DATA))}
exec /usr/bin/python3 -c 'import os, runpy, sys
sys.path[0] = os.environ["PYTHONPATH"]  # 不从当前目录找程序：你的项目里可能也有个 hub 文件夹
runpy.run_module("hub.cli", run_name="__main__", alter_sys=True)' "$@"
""", 0o755)


def install_program(claude: str, python: str) -> None:
    """程序副本、hub 命令、skill、开机自启。不碰数据。"""
    replace_dir(APP, fill_app)
    install_command()
    replace_dir(SKILL, lambda to: shutil.copytree(APP / "skill", to, dirs_exist_ok=True))
    path = [os.path.dirname(claude), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    env = {"HOME": str(USER_HOME), "USER": os.environ.get("USER") or USER_HOME.name, "LANG": "en_US.UTF-8",
           "PYTHONUNBUFFERED": "1", "CLAUDE_HUB_HOME": str(DATA), "PATH": ":".join(dict.fromkeys(path))}
    log = str(DATA / "logs/hub.log")
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    write(PLIST, plistlib.dumps({
        "Label": LABEL, "ProgramArguments": [python, "-m", "hub.main"], "WorkingDirectory": str(APP),
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10,
        "StandardOutPath": log, "StandardErrorPath": log, "EnvironmentVariables": env,
    }).decode(), 0o644)
    restart()
    install_updater({**env, "CLAUDE_HUB_AUTO": "1", "PATH": f"{CMD.parent}:{env['PATH']}"})  # 自检要找得到 hub 命令


def install_updater(env: dict) -> None:
    log = str(DATA / "logs/update.log")
    text = plistlib.dumps({
        "Label": UPDATE_LABEL, "ProgramArguments": ["/usr/bin/python3", str(APP / "installer.py"), "auto-update"],
        "StartCalendarInterval": UPDATE_AT, "StandardOutPath": log, "StandardErrorPath": log, "EnvironmentVariables": env,
    }).decode()
    if UPDATE_PLIST.is_file() and UPDATE_PLIST.read_text(encoding="utf-8") == text and loaded(UPDATE_LABEL):
        return
    write(UPDATE_PLIST, text, 0o644)
    if os.environ.get("CLAUDE_HUB_AUTO") and loaded(UPDATE_LABEL):
        return  # 正由这个定时任务跑着，重装它等于杀掉自己；新设置下次登录生效
    start(UPDATE_LABEL, UPDATE_PLIST)


def launchctl(*args):
    try:
        return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise Fail(f"管理后台程序：运行 launchctl 失败（{e}）。")


def loaded(label: str) -> bool:
    return launchctl("print", f"gui/{os.getuid()}/{label}").returncode == 0


def stop(label: str = LABEL) -> None:
    target = f"gui/{os.getuid()}/{label}"
    out = launchctl("bootout", target)  # 本来就没在跑时它会报错，属正常；以下面的查询结果为准
    end = time.time() + 15
    while loaded(label):  # bootout 是异步的，要等它真的没了
        if time.time() > end:
            raise Fail(f"停止后台程序：等了 15 秒它还在（{out.stderr.strip()}）。请注销或重启电脑后重试。")
        time.sleep(0.3)


def restart() -> None:
    if not PLIST.is_file():
        raise Fail(f"启动后台程序：没有 {PLIST}。请运行 install.sh update。")
    start(LABEL, PLIST)


def start(label: str, plist: Path) -> None:
    stop(label)
    r = launchctl("bootstrap", f"gui/{os.getuid()}", str(plist))
    if r.returncode:
        raise Fail(f"启动后台程序：系统拒绝了（代码 {r.returncode}：{r.stderr.strip()}）。"
                   "请在本机桌面的终端里运行 install.sh update 重试。")


def settle_croc() -> None:
    """大文件传输的设置：本机有 croc 才启用；没有就先把中转信息存起来，装了之后 update 会启用。"""
    conf, pending = DATA / "croc.json", DATA / "croc.pending.json"
    source = pending if pending.is_file() else conf
    if not source.is_file():
        return
    info = read_json(source, "读取大文件传输设置")
    if source == conf and info.get("bin"):
        return
    check_croc(info)
    found = shutil.which("croc")
    if found:
        write_json(conf, {"relay": info["relay"], "relay_pass": info["relay_pass"], "bin": os.path.abspath(found)})
        if pending.is_file():
            pending.unlink()
    else:
        write_json(pending, {"relay": info["relay"], "relay_pass": info["relay_pass"]})
        if conf.is_file():
            conf.unlink()
        print("提示：超过 20M 的文件暂时传不了，运行 brew install croc 后再运行 install.sh update。")


def check_croc(info) -> None:
    if not isinstance(info, dict) or not all(isinstance(info.get(k), str) for k in ("relay", "relay_pass")):
        raise Fail("读取大文件传输设置：缺少中转服务器地址或密码。")


def finish() -> int:
    """自检并给出提示。返回自检的退出码。"""
    print("\n正在自检（刚启动时可能要等十几秒）……", flush=True)
    code = subprocess.run(["/usr/bin/python3", str(APP / "doctor.py")],
                          env={**os.environ, "CLAUDE_HUB_HOME": str(DATA), "PYTHONDONTWRITEBYTECODE": "1"}).returncode
    if str(CMD.parent) not in os.environ.get("PATH", "").split(":"):
        print(f"\n注意：终端现在找不到 hub 命令。请运行下面这行，然后重新打开终端和 Claude：\n"
              f"  echo 'export PATH=\"$HOME/.local/bin:$PATH\"' >> ~/.zshrc")
    if code:
        print("\n程序已经装上，但自检有没通过的项（上面带 ✗ 的）。按说明处理后运行 install.sh update 再查一遍。")
    else:
        print("\n装好了。下一步：打开 Claude，对它说「加载 claude-hub」。")
    return code


# ---------- 子命令 ----------
def setup(claude: str, name: str, aliases: list, server: str, token: str, others: list, beat: str, croc) -> dict:
    """init 和 join 共同的部分。调用前已做完全部检查。返回自己的名册条目。"""
    from hub import sign
    from hub.core import HubError

    model_env = find_model_env()
    for d in (DATA, *(DATA / s for s in ("keys", "admin", "super", "files", "logs"))):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
    try:
        me = new_member(name, aliases, sign.keygen(DATA).strip())
    except HubError as e:
        raise Fail(f"生成钥匙：{e}")
    write(DATA / "token", token + "\n")
    write_json(DATA / "roster.json", {"beat_topic": beat, "members": others + [me]})
    write_json(DATA / "folders.json", {"folders": []})
    save_model_env(model_env)
    if croc:
        write_json(DATA / "croc.pending.json", croc)
    settle_croc()
    # 配置最后写：有它就代表数据齐了
    write_json(DATA / "config.json", {"me": name, "server": server, "token_file": str(DATA / "token"),
                                      "claude_bin": claude, **DEFAULTS})
    r = subprocess.run(
        ["/usr/bin/python3", "-c", "from hub import core; assert set(core.load_config()) == set(core.CONFIG_KEYS), "
                                   "'配置项和程序要求的不一致'; core.load_roster()"],
        cwd=str(SRC), capture_output=True, text=True,
        env={**os.environ, "CLAUDE_HUB_HOME": str(DATA), "PYTHONDONTWRITEBYTECODE": "1"})
    if r.returncode:
        (DATA / "config.json").unlink()
        raise Fail(f"核对配置：刚写好的配置读不通过（{r.stderr.strip().splitlines()[-1]}）。这是程序问题，请反馈。")
    install_program(claude, DEFAULTS["python"])
    return me


def check_server(server: str, token: str) -> None:
    from hub.core import HubError
    from hub.ntfy import Client
    try:
        Client(server, token)
    except (HubError, ValueError) as e:
        raise Fail(f"检查服务器地址：{e}")


def cmd_init(a) -> int:
    claude = check_fresh()
    check_names(a.name, a.alias, [])
    token = read_token(a.token_file)
    check_server(a.server, token)
    if (DATA / "croc.json").is_file():
        check_croc(read_json(DATA / "croc.json", "读取大文件传输设置"))
    setup(claude, a.name, a.alias, a.server, token, [], BEAT_TOPIC, None)
    return finish()


def cmd_invite(a) -> int:
    cfg = installed()
    roster = read_json(DATA / "roster.json", "读取名册")
    check_names(a.name, a.alias, roster["members"])
    token = read_token(a.token_file)
    out = Path(a.out).expanduser().absolute()
    real = out.parent.resolve()
    for d in (real, *real.parents):
        if (d / ".git").exists():
            raise Fail(f"生成邀请文件：{out} 在代码仓库 {d} 里，里面的口令可能被提交上传。请换个位置。")
    croc = None
    for f in (DATA / "croc.json", DATA / "croc.pending.json"):
        if f.is_file():
            info = read_json(f, "读取大文件传输设置")
            check_croc(info)
            croc = {"relay": info["relay"], "relay_pass": info["relay_pass"]}
            break
    invite = {"v": 1, "server": cfg["server"], "beat_topic": roster["beat_topic"], "members": roster["members"],
              "you": {"name": a.name, "aliases": a.alias, "inbox_topic": f"hub-in-{a.name}"},
              "token": token, "croc": croc}
    try:
        fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise Fail(f"生成邀请文件：{out} 已经存在，不覆盖。请换个文件名。")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(invite, f, ensure_ascii=False, indent=2)
    print(f"邀请文件已生成：{out}\n里面有凭据，请私下发给对方，用完就删掉。\n"
          "对方在程序目录里运行：./install.sh join 邀请文件")
    return 0


def cmd_join(a) -> int:
    claude = check_fresh()
    inv = read_json(Path(a.invite).expanduser(), "读取邀请文件")
    try:
        if inv["v"] != 1:
            raise Fail("读取邀请文件：版本和本机程序不一致。请双方用同一版程序。")
        you, members, server, token = inv["you"], inv["members"], inv["server"], inv["token"]
        name, aliases, beat, croc = you["name"], you["aliases"], inv["beat_topic"], inv["croc"]
        for m in members:
            _ = m["name"], m["aliases"], m["pubkey"], m["inbox_topic"]
        check_names(name, aliases, members)
        if you["inbox_topic"] != f"hub-in-{name}":
            raise Fail("读取邀请文件：收件频道和名字对不上。请让对方重新生成。")
    except (KeyError, TypeError) as e:
        raise Fail(f"读取邀请文件：内容不完整（{e}）。请让对方重新生成。")
    check_token(token)
    check_server(server, token)
    if croc is not None:
        check_croc(croc)
    me = setup(claude, name, aliases, server, token, members, beat, croc)
    code = finish()
    line = json.dumps(me, ensure_ascii=False, separators=(",", ":"))
    print(f"\n还差一步：把下面这一行发给邀请你的人，让他在程序目录里运行，其他成员会自动同步：\n"
          f"./install.sh register {shlex.quote(line)}\n\n"
          f"邀请文件里有凭据，现在请删掉它：{Path(a.invite).expanduser().absolute()}")
    return code


def cmd_register(a) -> int:
    installed()
    try:
        m = json.loads(a.json)
        name, aliases, pubkey, topic = m["name"], m["aliases"], m["pubkey"], m["inbox_topic"]
    except (ValueError, KeyError, TypeError) as e:
        raise Fail(f"登记成员：这行内容不完整（{type(e).__name__}: {e}）。请把对方给的整条命令原样复制过来。")
    if not isinstance(pubkey, str) or not pubkey.startswith("ssh-ed25519 ") or len(pubkey.splitlines()) != 1:
        raise Fail("登记成员：公钥格式不对，应该是一行、以 ssh-ed25519 开头。")
    roster = read_json(DATA / "roster.json", "读取名册")
    entry = {"name": name, "aliases": aliases, "pubkey": pubkey, "inbox_topic": topic, "since": m.get("since", round(time.time()))}
    if any(all(x[k] == entry[k] for k in ("name", "aliases", "pubkey", "inbox_topic")) for x in roster["members"]):
        print(f"{name} 已经登记过了，不用再做。（如果上次重启失败，请运行 install.sh update。）")
        return 0
    if pubkey.split()[:2] in [r["pubkey"].split()[:2] for r in roster.get("removed", [])]:
        raise Fail(f"登记成员：{name} 这把钥匙之前被移出过，不能再用。请对方卸载、删掉 ~/.claude-hub 后用新邀请重装。")
    check_names(name, aliases, roster["members"])
    if topic != f"hub-in-{name}":
        raise Fail(f"登记成员：收件频道应该是 hub-in-{name}。")
    roster["members"].append(entry)
    write_json(DATA / "roster.json", roster)
    restart()
    print(f"已登记 {name}，后台程序已重启。其他成员几分钟内会自动更新名册，不用再各自登记（对方要是旧版程序，得先 install.sh update）。")
    return 0


def cmd_remove(a) -> int:
    cfg = installed()
    roster = read_json(DATA / "roster.json", "读取名册")
    if a.name == cfg["me"]:
        raise Fail("移出成员：不能移出自己。这台不想用了请运行 install.sh uninstall。")
    gone = next((m for m in roster["members"] if m["name"] == a.name), None)
    if gone is None:
        raise Fail(f"移出成员：名册里没有 {a.name}，现有 {'、'.join(m['name'] for m in roster['members'])}。")
    roster["members"].remove(gone)
    roster["removed"] = [*roster.get("removed", []), {"name": a.name, "pubkey": " ".join(gone["pubkey"].split()[:2])}]
    write_json(DATA / "roster.json", roster)
    restart()
    print(f"已移出 {a.name}，后台程序已重启。其他成员几分钟内会自动跟上。\n"
          f"服务器上的账号还在，要彻底断开请在服务器上运行：ntfy user del hub-{a.name}")
    return 0


def cmd_update(a) -> int:
    cfg = installed()
    check_sources()
    check_ours()
    claude = cfg.get("claude_bin", "")
    if not os.access(claude, os.X_OK):
        raise Fail(f"检查 claude：配置里记的 {claude} 已经不存在。请在终端运行 command -v claude，"
                   f"把结果填到 {DATA / 'config.json'} 的 claude_bin 一项，再运行 update。")
    check_version(claude)
    python = a.python or cfg.get("python", DEFAULTS["python"])
    check_python(python)
    model_env = find_model_env()
    if not model_env and (DATA / "claude_env.json").is_file():
        print(f"这次没找到第三方模型的设置，沿用上次存的。要改回官方账号就删掉 {DATA / 'claude_env.json'}。")
    save_model_env(model_env)
    added = {k: v for k, v in DEFAULTS.items() if k not in cfg}
    new = {**cfg, **added, "python": python}
    if new != cfg:  # 新版程序多了配置项，或者这次指定了 Python；其他已有的一律不动
        write_json(DATA / "config.json", new)
    if added:
        print(f"配置里补上了新增的项：{'、'.join(added)}")
    settle_croc()
    install_program(claude, python)
    return finish()


# ---------- 每天自动更新 ----------
def git_env() -> dict:
    """后台没有终端里设的代理，补上；终端也没设就用系统设置里的。"""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for k, v in urllib.request.getproxies().items():
        if k in ("http", "https"):
            env[f"{k}_proxy"] = v
    env.update({k: v for k, v in shell_env().items() if k.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")})
    return env


def fetch_source(repo: str) -> None:
    """把自动更新用的那份源码拉到最新。刚睡醒时网络可能还没通，多试几次。"""
    env = git_env()
    for left in (2, 1, 0):
        try:
            if CLONE.is_dir():
                git(CLONE, "remote", "set-url", "origin", repo)
                git(CLONE, "pull", "--ff-only", "-q", env=env)
            else:
                work = Path(tempfile.mkdtemp(dir=str(CLONE.parent), prefix=".claude-hub-src-"))
                try:
                    git(work, "clone", "-q", repo, "new", env=env)
                    (work / "new/.git" / MARK).write_text("claude-hub 自动更新用的源码，卸载时会删掉。\n", encoding="utf-8")
                    os.rename(work / "new", CLONE)
                finally:
                    shutil.rmtree(work)  # 只删本函数刚建的临时目录
            return
        except Fail:
            if not left:
                raise
            time.sleep(RETRY_SEC)


def check_clone() -> None:
    if CLONE.is_symlink() or (CLONE.exists() and not (CLONE / ".git" / MARK).is_file()):
        raise Fail(f"检查源码位置：{CLONE} 已经存在，但不是自动更新建的，不敢动它。请自己挪走。")


def wait_idle(store) -> None:
    """更新要重启后台程序，正在做的任务会断掉，所以等它做完。"""
    for _ in range(BUSY_TRIES):
        if not store.one("SELECT id FROM tasks WHERE dir='in' AND state='running'"):
            return
        time.sleep(BUSY_SEC)
    raise Fail("等任务做完：一直有别人派来的任务在做，这次没更新，明天再试。")


def auto_update(store) -> None:
    repo = installed().get("update_repo", DEFAULTS["update_repo"])
    if not repo:
        return print("自动更新是关着的。")
    check_clone()
    fetch_source(repo)
    new, old = git_version(CLONE), app_version()
    if old and old[0] >= new[0]:
        return print(f"已经是最新：{old[1][:8]}")
    wait_idle(store)
    r = subprocess.run([str(CLONE / "install.sh"), "update"], capture_output=True, text=True, timeout=900)
    print(r.stdout + r.stderr)
    if r.returncode:
        why = [x.strip() for x in (r.stdout + r.stderr).splitlines() if x.strip().startswith(("✗", "失败"))]
        what = "新版装上了，但自检没通过" if app_version() == new else "新版没装上，还是旧的"
        raise Fail(f"安装新版 {new[1][:8]}：{what}。{' '.join(why)[:500]}")
    store.event("update", f"已自动更新到 {new[1][:8]}")


def cmd_auto_update(a) -> int:
    print(time.strftime("\n[%Y-%m-%d %H:%M:%S] 检查更新"))
    installed()
    from hub.core import Store
    store = Store()
    try:
        auto_update(store)
    except Exception as e:  # 没人盯着这个进程，任何失败都要传到主人那里；同一个原因只说一次
        text = str(e) if isinstance(e, Fail) else f"{type(e).__name__}: {e}"
        print(f"失败：{text}", file=sys.stderr)
        if store.get("update.failed") != text:
            store.put("update.failed", text)
            store.event("error", f"自动更新失败：{text}")
            store.tell(f"claude-hub 自动更新失败：{text}")
        return 1
    store.put("update.failed", None)
    return 0


def cmd_uninstall(a) -> int:
    check_ours()
    check_clone()
    stop(UPDATE_LABEL)
    stop()
    for f in (PLIST, UPDATE_PLIST):
        if f.is_file():
            f.unlink()
    if CMD.is_file():
        CMD.unlink()
    for d in (APP, SKILL, CLONE):
        if d.is_dir():
            shutil.rmtree(d)  # 上面已确认：固定路径、不是软链接、有标记
    print(f"已卸载。你的数据（钥匙、口令、记录）还留在 {DATA}，确定不要了请自己删掉。")
    return 0


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(prog="install.sh", description="安装和管理 claude-hub")
    sub = ap.add_subparsers(dest="cmd", metavar="命令")

    def add(name, fn, help_):
        p = sub.add_parser(name, help=help_)
        p.set_defaults(fn=fn)
        return p

    for p in (add("init", cmd_init, "第一台电脑安装"), add("invite", cmd_invite, "给新成员生成邀请文件")):
        p.add_argument("--name", required=True, help="名字（小写字母、数字、短横线）")
        p.add_argument("--alias", action="append", default=[], help="别名，可多次给，可用中文")
        p.add_argument("--token-file", required=True, help="存着通行口令的文件")
    sub.choices["init"].add_argument("--server", required=True, help="消息服务器地址，如 https://域名")
    sub.choices["invite"].add_argument("--out", required=True, help="邀请文件存到哪")
    add("join", cmd_join, "用邀请文件安装").add_argument("invite", help="邀请文件")
    add("register", cmd_register, "登记新成员").add_argument("json", help="对方给的那一行")
    add("remove", cmd_remove, "把成员移出名册").add_argument("name", help="名字")
    add("update", cmd_update, "更新程序并重启").add_argument(
        "--python", help="后台程序改用哪个 Python（完整路径，3.9 以上）；记进配置，以后更新沿用")
    add("auto-update", cmd_auto_update, "有新版就下载并更新（每天自动运行）")
    add("uninstall", cmd_uninstall, "卸载（保留数据）")

    a = ap.parse_args(["uninstall"] + argv[1:] if argv[:1] == ["--uninstall"] else argv)
    if not a.cmd:
        ap.print_help()
        return 0
    try:
        return a.fn(a)
    except Fail as e:
        print(f"失败：{e}", file=sys.stderr)
    except OSError as e:
        print(f"失败：读写文件时出错（{e}）。请检查这个位置的权限和磁盘空间后重试。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    sys.exit(main(sys.argv[1:]))
