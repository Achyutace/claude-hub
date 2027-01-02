"""安装程序和自检的测试。全部在临时目录里跑：HOME 是假的，launchctl 和 claude 是假的，服务器是本机假 ntfy。

绝不碰真实的 launchd 和主目录：每个子进程都显式给 env，且 PATH 最前面是假命令。
"""
import json
import os
import plistlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.fake_ntfy import FakeNtfy

REPO = Path(__file__).resolve().parent.parent
TOKEN_A, TOKEN_B = "tk_SECRETaaaa", "tk_SECRETbbbb"

FAKE_LAUNCHCTL = """#!/usr/bin/python3
import json, os, plistlib, sqlite3, sys, time
home = os.environ["HOME"]
args = sys.argv[1:]
with open(home + "/launchctl.log", "a") as f:
    f.write(" ".join(args) + "\\n")
flag = home + "/launchctl.loaded" + (".update" if "claude-hub.update" in args[-1] else "")
if args[0] == "print":
    sys.exit(0 if os.path.exists(flag) else 113)
if args[0] == "bootout":
    if not os.path.exists(flag):
        sys.exit(3)
    os.remove(flag)
if args[0] == "bootstrap" and "claude-hub.update" in args[2]:
    open(flag, "w").close()
elif args[0] == "bootstrap":
    with open(args[2], "rb") as f:
        data = plistlib.load(f)["EnvironmentVariables"]["CLAUDE_HUB_HOME"]
    db = sqlite3.connect(data + "/hub.db")
    db.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    db.execute("INSERT OR REPLACE INTO kv VALUES('alive', ?)", (json.dumps(time.time()),))
    db.commit()
    open(flag, "w").close()
"""
FAKE_CLAUDE = """#!/bin/sh
if [ "$1" = auth ]; then [ ! -e "$HOME/logged-out" ]; exit; fi
cat "$HOME/claude-version" 2>/dev/null && exit
[ "$1" = -p ] && echo "OK $ANTHROPIC_AUTH_TOKEN" >> "$HOME/asked" && echo OK && exit
echo "2.1.358 (fake)"
"""


def script(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


class Machine:
    """一台假电脑：自己的 HOME、假命令、程序源码副本。"""

    def __init__(self, root: Path, src: Path):
        self.home, self.src = root / "主 目录", src
        self.bin = root / "假 命令"
        script(self.bin / "launchctl", FAKE_LAUNCHCTL)
        script(self.bin / "claude", FAKE_CLAUDE)
        (root / "tmp").mkdir()
        self.home.mkdir()
        self.env = {"HOME": str(self.home), "USER": "tester", "LANG": "en_US.UTF-8", "SHELL": "/bin/sh",
                    "TMPDIR": str(root / "tmp"),
                    "PATH": f"{self.bin}:{self.home}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
        assert shutil.which("launchctl", path=self.env["PATH"]) == str(self.bin / "launchctl")
        self.data = self.home / ".claude-hub"
        self.app = self.home / ".local/share/claude-hub"
        self.cmd = self.home / ".local/bin/hub"
        self.skill = self.home / ".claude/skills/claude-hub"
        self.plist = self.home / "Library/LaunchAgents/com.claude-hub.hub.plist"

    def run(self, *args, sh=None):
        return subprocess.run([str(sh or self.src / "install.sh"), *args], env=self.env, capture_output=True,
                              text=True, encoding="utf-8", timeout=90, cwd=str(self.home))

    def doctor(self):
        return subprocess.run(["/usr/bin/python3", str(self.app / "doctor.py")], env=self.env, capture_output=True,
                              text=True, encoding="utf-8", timeout=90, cwd=str(self.home))

    def json(self, name):
        return json.loads((self.data / name).read_text(encoding="utf-8"))

    def snapshot(self):
        return {str(p.relative_to(self.data)): p.read_bytes() for p in self.data.rglob("*")
                if p.is_file() and p.name != "hub.db"}


class InstallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "带 空格"
        self.src = self.root / "源 码"
        shutil.copytree(REPO, self.src, ignore=shutil.ignore_patterns(".git", "__pycache__", "docs"))
        # 还没写好的文件放空替身
        names = "__init__ core sign origin bus ntfy files access gate run resident admin lease super cli main"
        for rel in [f"hub/{n}.py" for n in names.split()] + ["approvers/dialog.py", "skill/SKILL.md"]:
            p = self.src / rel
            if not p.exists():
                p.parent.mkdir(exist_ok=True)
                p.write_text("", encoding="utf-8")
        acl = {TOKEN_A: {"hub-in-alice": "ro", "hub-beat": "rw"}, TOKEN_B: {"hub-in-bob": "ro", "hub-beat": "rw"}}
        self.server = FakeNtfy(acl=acl).start()
        self.addCleanup(self.server.stop)
        for n, t in (("a", TOKEN_A), ("b", TOKEN_B)):
            (self.root / f"token-{n}").write_text(t + "\n")
        self.a = self.machine("a")

    def machine(self, n):
        (self.root / n).mkdir()
        return Machine(self.root / n, self.src)

    def ok(self, r):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.clean(r)
        return r

    def bad(self, r, text):
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("失败", r.stderr)
        self.assertIn(text, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.clean(r)

    def clean(self, r):
        for t in (TOKEN_A, TOKEN_B):
            self.assertNotIn(t, r.stdout + r.stderr)

    def init(self, m=None, name="alice", extra=()):
        return (m or self.a).run("init", "--name", name, "--alias", "阿丽", "--server", self.server.url,
                                 "--token-file", str(self.root / "token-a"), *extra)

    def invite(self, out, name="bob", alias="小波"):
        return self.a.run("invite", "--name", name, "--alias", alias,
                          "--token-file", str(self.root / "token-b"), "--out", str(out))

    def assert_nothing_installed(self, m):
        for p in (m.data, m.app, m.cmd, m.skill, m.plist, m.home / "launchctl.log"):
            self.assertFalse(p.exists(), p)

    # ---------- 全流程 ----------
    def test_two_machines(self):
        a, b = self.a, self.machine("b")
        out = self.ok(self.init()).stdout
        self.assertNotIn("✗", out)
        self.assertIn("装好了", out)
        invite = self.root / "邀请 bob.json"
        self.ok(self.invite(invite))
        self.assertEqual(invite.stat().st_mode & 0o777, 0o600)
        self.bad(self.invite(invite), "已经存在")
        r = self.ok(b.run("join", str(invite)))
        self.assertNotIn("✗", r.stdout)
        self.assertIn("删掉", r.stdout)
        self.assertTrue(invite.exists())
        line = next(x for x in r.stdout.splitlines() if x.startswith("./install.sh register "))
        args = shlex.split(line)[1:]
        self.assertIn("已登记", self.ok(a.run(*args)).stdout)
        self.assertEqual(a.json("roster.json"), b.json("roster.json"))
        self.assertEqual([m["name"] for m in a.json("roster.json")["members"]], ["alice", "bob"])
        self.assertIn("已经登记过", self.ok(a.run(*args)).stdout)
        changed = json.loads(args[1])
        changed["aliases"] = ["别的"]
        self.bad(a.run("register", json.dumps(changed)), "重复")
        for m in (a, b):
            for p in [m.data, *m.data.iterdir(), *(m.data / "keys").glob("id_ed25519")]:
                if p.name.startswith("hub.db"):
                    continue
                want = 0o700 if p.is_dir() else 0o644 if p.suffix == ".pub" else 0o600
                self.assertEqual(p.stat().st_mode & 0o777, want, p)
            self.assertEqual((m.data / "folders.json").read_text().count("[]"), 1)

        self.bad(a.run("remove", "alice"), "不能移出自己")
        self.bad(a.run("remove", "nobody"), "没有 nobody")
        self.assertIn("已移出 bob", self.ok(a.run("remove", "bob")).stdout)
        r = a.json("roster.json")
        self.assertEqual(([m["name"] for m in r["members"]], [x["name"] for x in r["removed"]]), (["alice"], ["bob"]))
        self.bad(a.run(*args), "移出过")

    # ---------- 装出来的东西 ----------
    def test_program_files_and_plist(self):
        a = self.a
        link = self.root / "快捷 方式.sh"
        link.symlink_to(self.src / "install.sh")
        self.ok(a.run("init", "--name", "alice", "--server", self.server.url,
                      "--token-file", str(self.root / "token-a"), sh=link))
        self.assertTrue((a.app / ".claude-hub-app").is_file())
        self.assertFalse((a.app / "tests").exists())
        self.assertFalse(list(a.app.parent.glob(".claude-hub-*")))
        self.assertTrue((a.skill / "SKILL.md").is_file())
        p = plistlib.loads(a.plist.read_bytes())
        self.assertEqual(p["ProgramArguments"], ["/usr/bin/python3", "-m", "hub.main"])
        self.assertEqual(p["WorkingDirectory"], str(a.app))
        self.assertEqual((p["RunAtLoad"], p["KeepAlive"], p["ThrottleInterval"]), (True, True, 10))
        self.assertEqual(p["StandardErrorPath"], str(a.data / "logs/hub.log"))
        env = p["EnvironmentVariables"]
        self.assertEqual(set(env), {"HOME", "USER", "LANG", "PYTHONUNBUFFERED", "CLAUDE_HUB_HOME", "PATH"})
        self.assertTrue(env["PATH"].startswith(str(a.bin) + ":/opt/homebrew/bin:"))
        cfg = a.json("config.json")
        self.assertEqual(cfg["claude_bin"], str(a.bin / "claude"))
        self.assertEqual(cfg["approval_cmd"], ["/usr/bin/python3", str(a.app / "approvers/dialog.py")])
        log = (a.home / "launchctl.log").read_text()
        self.assertLess(log.index("bootout"), log.index("bootstrap"))
        # hub 命令在带空格的路径下能跑起来
        (a.app / "hub/cli.py").write_text("import sys; print(sys.argv[1:])\n")
        r = subprocess.run(["hub", "a b"], env=a.env, capture_output=True, text=True, cwd=str(a.home))
        self.assertEqual(r.stdout.strip(), "['a b']", r.stderr)
        # 当前目录里有同名的 hub 文件夹时，仍然运行装好的那份
        trap = self.root / "别的项目"
        (trap / "hub").mkdir(parents=True)
        (trap / "hub/__init__.py").write_text("raise SystemExit('跑错了地方')\n")
        r = subprocess.run(["hub", "x"], env=a.env, capture_output=True, text=True, cwd=str(trap))
        self.assertEqual(r.stdout.strip(), "['x']", r.stderr)

    def test_claude_found_by_login_shell(self):
        a = self.a
        other = self.root / "别处/claude"
        script(other, FAKE_CLAUDE)
        (a.bin / "claude").unlink()
        script(a.bin / "shell", f'#!/bin/sh\necho 欢迎语\n[ "$1" = -ilc ] && exec /bin/sh -c "$2"\necho {shlex.quote(str(other))}\n')
        a.env["SHELL"] = str(a.bin / "shell")
        self.ok(self.init())
        self.assertEqual(a.json("config.json")["claude_bin"], str(other))

    # ---------- 拒绝的情形 ----------
    def test_refusals_leave_nothing(self):
        self.bad(self.init(name="Bad_Name"), "名字")
        self.bad(self.init(name="a" * 21), "名字")
        self.bad(self.init(extra=("--alias", "有 空格")), "别名")
        self.bad(self.init(extra=("--alias", "alice")), "重复")
        (self.src / "hub/files.py").unlink()
        (self.src / "skill/SKILL.md").unlink()
        r = self.init()
        self.bad(r, "hub/files.py")
        self.assertIn("skill/SKILL.md", r.stderr)
        self.assert_nothing_installed(self.a)

    def test_no_claude(self):
        (self.a.bin / "claude").unlink()
        script(self.a.bin / "shell", "#!/bin/sh\nexit 1\n")
        self.a.env["SHELL"] = str(self.a.bin / "shell")
        self.bad(self.init(), "找不到 claude")
        self.assert_nothing_installed(self.a)

    def test_twice_and_alias_clash_and_git(self):
        self.ok(self.init())
        before = self.a.snapshot()
        self.bad(self.init(), "update")
        self.bad(self.invite(self.root / "x.json", alias="阿丽"), "重复")
        self.bad(self.invite(self.root / "x.json", name="alice"), "重复")
        (self.root / "repo/.git").mkdir(parents=True)
        (self.root / "repo/sub").mkdir()
        self.bad(self.invite(self.root / "repo/sub/i.json"), "仓库")
        self.assertFalse((self.root / "repo/sub/i.json").exists())
        self.assertFalse((self.root / "x.json").exists())
        self.assertEqual(self.a.snapshot(), before)

    def test_foreign_command_kept(self):
        script(self.a.cmd, "#!/bin/sh\necho other\n")
        self.bad(self.init(), "别的程序")
        self.assertEqual(self.a.cmd.read_text(), "#!/bin/sh\necho other\n")
        self.assertFalse(self.a.data.exists())
        self.assertFalse(self.a.app.exists())

    # ---------- 更新、卸载 ----------
    def test_update_and_uninstall(self):
        a = self.a
        self.ok(self.init())
        before = a.snapshot()
        (self.src / "hub/files.py").write_text("# 新版\n")
        self.ok(a.run("update"))
        self.assertEqual((a.app / "hub/files.py").read_text(), "# 新版\n")
        self.assertEqual(a.snapshot(), before)
        other = a.home / ".claude/skills/别人的"
        other.mkdir()
        self.ok(a.run("--uninstall"))
        for p in (a.app, a.cmd, a.skill, a.plist, a.home / "launchctl.loaded", a.home / "launchctl.loaded.update",
                  a.plist.with_name("com.claude-hub.update.plist")):
            self.assertFalse(p.exists(), p)
        self.assertTrue(other.is_dir())
        self.assertEqual(a.snapshot(), before)
        self.ok(a.run("update"))  # 卸载后靠 update 装回来
        cfg = a.json("config.json")
        del cfg["patrol_sec"]
        cfg["admin_model"] = "haiku"
        (a.data / "config.json").write_text(json.dumps(cfg))
        self.assertIn("patrol_sec", self.ok(a.run("update")).stdout)  # 新增的配置项补上，改过的不动
        self.assertEqual((a.json("config.json")["patrol_sec"], a.json("config.json")["admin_model"]), (600, "haiku"))

    def test_auto_update(self):
        """真 git、假 launchd：有新版才装，做着任务就等，失败告诉主人一次。"""
        a, repo = self.a, self.root / "远端 仓库"
        p = self.src / "installer.py"
        p.write_text(p.read_text().replace("RETRY_SEC, BUSY_SEC, BUSY_TRIES = 60, 60, 180", "RETRY_SEC, BUSY_SEC, BUSY_TRIES = 0, 0, 3"))
        shutil.copytree(self.src, repo)

        def git(*args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                                  capture_output=True, text=True, env={**a.env, "GIT_COMMITTER_DATE": f"{self.clock} +0000"}).stdout.strip()

        def commit():
            self.clock += 10
            git("add", "-A")
            git("commit", "-q", "-m", "x")
            return git("rev-parse", "HEAD")

        def auto():
            return subprocess.run(["/usr/bin/python3", str(a.app / "installer.py"), "auto-update"], capture_output=True, text=True,
                                  env={**job["EnvironmentVariables"], "TMPDIR": a.env["TMPDIR"], "SHELL": "/bin/sh"}, timeout=90)

        def sql(q):
            with sqlite3.connect(str(a.data / "hub.db")) as db:
                return db.execute(q).fetchall()

        self.clock = 1700000000
        git("init", "-q", "-b", "main")
        commit()
        self.ok(self.init())
        job = plistlib.loads(a.plist.with_name("com.claude-hub.update.plist").read_bytes())
        self.assertEqual(job["ProgramArguments"][1:], [str(a.app / "installer.py"), "auto-update"])
        self.assertEqual(job["StartCalendarInterval"], {"Hour": 5, "Minute": 0})
        cfg = a.json("config.json")
        (a.data / "config.json").write_text(json.dumps({**cfg, "update_repo": str(repo)}))
        self.ok(auto())  # 不是用 git 装的，没有版本记录：更新一次就有了
        (repo / "hub/files.py").write_text("# 新版\n")
        new = commit()
        self.ok(auto())
        self.assertEqual((a.app / "hub/files.py").read_text(), "# 新版\n")
        self.assertEqual(json.loads((a.app / "VERSION").read_text())[1], new)
        log = (a.home / "launchctl.log").read_text()
        self.assertEqual(log.count("com.claude-hub.update.plist"), 1)  # 更新时不能把自己这个定时任务重装
        self.assertIn("已经是最新", self.ok(auto()).stdout)
        self.assertEqual((a.home / "launchctl.log").read_text(), log)
        # 有任务在做：不打断，说一次
        (repo / "hub/files.py").write_text("# 更新的\n")
        commit()
        sql("INSERT INTO tasks(id,dir,peer,text,state,created,updated) VALUES('t','in','bob','x','running',0,0)")
        for _ in range(2):
            self.bad(auto(), "等任务做完")
        self.assertEqual(len(sql("SELECT * FROM news")), 1)
        self.assertEqual((a.app / "hub/files.py").read_text(), "# 新版\n")
        sql("DELETE FROM tasks")
        self.ok(auto())
        self.assertEqual((a.app / "hub/files.py").read_text(), "# 更新的\n")
        # 新版是坏的：没装上，旧的照常
        (repo / "hub/files.py").unlink()
        commit()
        self.bad(auto(), "新版没装上")
        self.assertTrue((a.app / "hub/files.py").is_file())
        # 仓库连不上；关掉自动更新
        (a.data / "config.json").write_text(json.dumps({**cfg, "update_repo": str(self.root / "没有")}))
        self.bad(auto(), "运行 git pull")
        (a.data / "config.json").write_text(json.dumps({**cfg, "update_repo": ""}))
        self.assertIn("关着", self.ok(auto()).stdout)
        self.ok(a.run("uninstall"))
        self.assertFalse((a.home / ".local/share/claude-hub-src").exists())

    def test_update_python(self):
        a = self.a
        self.ok(self.init())
        used = lambda: plistlib.loads(a.plist.read_bytes())["ProgramArguments"][0]
        self.assertEqual((used(), a.json("config.json")["python"]), ("/usr/bin/python3",) * 2)
        other, old = self.root / "别的 python", self.root / "旧 python"
        script(other, '#!/bin/sh\nexec /usr/bin/python3 "$@"\n')
        script(old, "#!/bin/sh\nexit 1\n")
        self.ok(a.run("update", "--python", str(other)))
        self.assertEqual((used(), a.json("config.json")["python"]), (str(other),) * 2)
        self.ok(a.run("update"))  # 不再指定也沿用
        self.assertEqual(used(), str(other))
        for wrong in (old, self.root / "没有", "python3"):
            self.bad(a.run("update", "--python", str(wrong)), "检查 Python")
        self.assertEqual((used(), a.json("config.json")["python"]), (str(other),) * 2)

    def test_uninstall_refuses_unmarked_or_link(self):
        a = self.a
        self.ok(self.init())
        (a.app / ".claude-hub-app").unlink()
        self.bad(a.run("uninstall"), "不像是")
        self.assertTrue(a.app.is_dir() and a.plist.exists())
        shutil.rmtree(a.app)
        real = self.root / "真目录"
        real.mkdir()
        (real / ".claude-hub-app").write_text("")
        a.app.symlink_to(real)
        self.bad(a.run("uninstall"), "不像是")
        self.assertTrue((real / ".claude-hub-app").exists())

    def test_croc_later(self):
        a, b = self.a, self.machine("b")
        self.ok(self.init())
        (a.data / "croc.json").write_text(json.dumps({"relay": "r:1", "relay_pass": "p"}))
        invite = self.root / "i.json"
        self.ok(self.invite(invite))
        self.assertIn("brew install croc", self.ok(b.run("join", str(invite))).stdout)
        self.assertFalse((b.data / "croc.json").exists())
        script(b.bin / "croc", "#!/bin/sh\n")
        self.ok(b.run("update"))
        self.assertEqual(b.json("croc.json"), {"relay": "r:1", "relay_pass": "p", "bin": str(b.bin / "croc")})

    # ---------- 自检 ----------
    def test_doctor(self):
        a = self.a
        self.ok(self.init())
        r = self.ok(a.doctor())
        self.assertNotIn("✗", r.stdout)
        self.assertIn("! 大文件传输", r.stdout)
        self.assertTrue(all(re.match("[✓!] ", x) for x in r.stdout.splitlines()), r.stdout)
        # 开放了桌面上的文件夹：只提醒
        (a.data / "folders.json").write_text(json.dumps({"folders": [{"path": str(a.home / "Desktop/x")}]}))
        r = self.ok(a.doctor())
        line = next(x for x in r.stdout.splitlines() if x.startswith("! 桌面"))
        self.assertIn("完全磁盘访问权限", line)
        self.assertRegex(line, "粘贴 /.*[Pp]ython")
        # 各种坏情况
        (a.data / "token").chmod(0o644)
        (a.home / "logged-out").write_text("")
        (a.home / "launchctl.loaded").unlink()
        self.server.stop()
        r = a.doctor()
        self.server.start()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        for item in ("claude 登录", "文件权限", "服务器", "通行口令", "后台程序"):
            self.assertRegex(r.stdout, f"✗ {item}：.*怎么修")
        self.clean(r)

    def test_third_party_model(self):
        """接 DeepSeek 之类：设置要带给后台，密钥不打印；官方账号则不带。"""
        a, key = self.a, "sk-third-party-xyz"
        (a.home / ".claude").mkdir()
        conf = a.home / ".claude/settings.json"
        url = "https://api.deepseek.com/anthropic"
        conf.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": url}}))
        self.bad(self.init(), "没找到密钥")
        self.assert_nothing_installed(a)
        a.env["ANTHROPIC_AUTH_TOKEN"] = key  # 地址写在设置文件里，密钥在环境变量里，也要能凑齐
        a.env["CLAUDE_CODE_SESSION_ID"] = "abc"
        r = self.ok(self.init())
        self.assertNotIn(key, r.stdout + r.stderr)
        self.assertIn("✓ claude 登录：第三方模型能正常回答", r.stdout)
        self.assertEqual(a.json("claude_env.json"), {"ANTHROPIC_BASE_URL": url, "ANTHROPIC_AUTH_TOKEN": key})
        self.assertEqual((a.data / "claude_env.json").stat().st_mode & 0o777, 0o600)
        self.assertIn(key, (a.home / "asked").read_text(), "自检没有用第三方的密钥")
        del a.env["ANTHROPIC_AUTH_TOKEN"]
        conf.write_text("{}")
        self.assertIn("沿用上次存的", self.ok(a.run("update")).stdout)
        self.assertTrue((a.data / "claude_env.json").is_file())

    def test_official_account_ignores_api_key(self):
        self.a.env.update(ANTHROPIC_API_KEY="sk-x", ANTHROPIC_BASE_URL="https://api.anthropic.com")
        self.ok(self.init())
        self.assertFalse((self.a.data / "claude_env.json").exists())

    def test_old_claude(self):
        (self.a.home / "claude-version").write_text("2.1.300 (Claude Code)\n")
        self.bad(self.init(), "至少要 2.1.358")
        self.assert_nothing_installed(self.a)

    def test_wrong_token_and_no_args(self):
        (self.root / "token-a").write_text(TOKEN_B)
        r = self.init()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("✗ 通行口令", r.stdout)
        self.clean(r)
        self.assertIn("uninstall", self.ok(self.a.run()).stdout)


if __name__ == "__main__":
    unittest.main()
