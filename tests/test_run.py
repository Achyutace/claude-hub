"""干活会话。claude 用假的顶替；真实隔离效果另有实测，结论见 run.py 的注释。"""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from hub import access, core, run
from hub.core import HubError

FAKE = r'''#!/usr/bin/python3
import json, os, sys, subprocess, time
here = os.path.dirname(os.path.abspath(__file__))
json.dump({"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd(), "stdin": sys.stdin.read()}, open(here + "/seen.json", "w"))
exec(open(here + "/act.py").read())
'''
OK = 'print(json.dumps({"is_error": False, "result": "做完了", "total_cost_usd": 0.5}))'


class RunTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(access.canon(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.root)
        self.dir, self.data, self.out = self.root / "项目 甲", self.root / "data", self.root / "项目 甲/.claude-hub/1/out"
        for d in (self.data, self.out):
            d.mkdir(parents=True)
        self.bin = self.root / "claude"
        self.bin.write_text(FAKE)
        self.bin.chmod(0o755)
        self.talks = self.root / "projects"
        for p in (mock.patch.object(core, "HOME", self.data), mock.patch.dict(os.environ, CLAUDE_HUB_TRANSCRIPTS=str(self.talks))):
            p.start()
            self.addCleanup(p.stop)
        self.cfg = {"claude_bin": str(self.bin), "task_timeout_sec": 20, "worker_network_allow": ["pypi.org"],
                    "worker_extra_read": ["/extra"]}

    def go(self, act=OK, text="写一首诗", rwx="rwx", **task):
        (self.root / "act.py").write_text(act)
        self.started = []
        r = run.work({"id": "1", "peer": "bob", "text": text, **task}, str(self.dir), rwx, "sonnet", self.cfg, self.started.append)
        self.seen = json.loads((self.root / "seen.json").read_text())
        return r

    def arg(self, name):
        return self.seen["argv"][self.seen["argv"].index(name) + 1]

    def test_ok(self):
        with mock.patch.dict(os.environ, CLAUDE_CODE_SESSION_ID="x", SECRET="y"):
            r = self.go(files=["/f/附件.txt"], out_dir=str(self.out))
        self.assertEqual((r["ok"], r["text"], r["cost"]), (True, "做完了", 0.5))
        self.assertEqual([r["session_id"]], self.started)
        self.assertEqual(self.arg("--session-id"), r["session_id"])
        self.assertEqual(self.seen["stdin"], "写一首诗")
        self.assertEqual(self.seen["cwd"], str(self.dir))
        note = self.arg("--append-system-prompt")
        for w in ("bob", str(self.dir), "/f/附件.txt", str(self.out)):
            self.assertIn(w, note)
        env = self.seen["env"]
        self.assertNotIn("SECRET", env)
        self.assertEqual([k for k in env if k.startswith("CLAUDE")], ["CLAUDE_CODE_TMPDIR"])
        self.assertLess(len(env["CLAUDE_CODE_TMPDIR"]), 40)  # 太长会退回全机共用的目录
        self.assertFalse(os.path.exists(env["CLAUDE_CODE_TMPDIR"]))

    def test_levels(self):
        want = {"r": "Read,Glob,Grep", "rw": "Read,Glob,Grep,Edit,Write", "rwx": "Read,Glob,Grep,Edit,Write,Bash"}
        for rwx, tools in want.items():
            with self.subTest(rwx=rwx):
                self.go(rwx=rwx)
                conf = json.loads(self.arg("--settings"))
                self.assertEqual(self.arg("--tools"), tools)
                self.assertEqual(self.arg("--permission-mode"), "dontAsk")
                self.assertEqual(self.arg("--setting-sources"), "")
                self.assertIn("--restricted", self.seen["argv"])
                self.assertIn("--strict-mcp-config", self.seen["argv"])
                allow = conf["permissions"]["allow"]
                self.assertEqual(allow[0], f"Read(/{self.dir}/**)")
                self.assertEqual("Bash" in allow, "x" in rwx)
                self.assertEqual(any(a.startswith("Edit(") for a in allow), "w" in rwx)
                self.assertEqual(conf["permissions"]["deny"], [f"Read(/{self.data}/**)"])
                box = conf["sandbox"]
                self.assertTrue(box["enabled"] and box["failIfUnavailable"] and not box["allowUnsandboxedCommands"])
                self.assertEqual(box["filesystem"]["denyRead"], ["/"])
                self.assertEqual(len(box["filesystem"]["allowWrite"]), 2)
                self.assertIn("/private/tmp/claude", box["filesystem"]["denyWrite"])
                self.assertIn("/extra", box["filesystem"]["allowRead"])
                self.assertEqual(box["network"], {"strictAllowlist": True, "allowedDomains": ["pypi.org"]})

    def test_nothing_broad_is_readable(self):
        home = access.canon(Path.home())
        for p in run.settings(str(self.dir), "rwx", self.cfg, "/private/tmp/x")["sandbox"]["filesystem"]["allowRead"]:
            for secret in (home, "/private/tmp", "/private/var/folders", "/Volumes", "/Users/Shared", "/System/Volumes/Data"):
                self.assertFalse(access.inside(secret, p), p)

    def test_talks(self):
        """只抽这个文件夹下的对话，只要文字；撞名的目录、命令输出、子代理都不要。"""
        d = self.talks / "-same-dir-name"
        d.mkdir(parents=True)

        def say(name, cwd, *entries):
            (d / f"{name}.jsonl").write_text("".join(json.dumps({"timestamp": "2027-01-01T00:00:00Z", "cwd": cwd, **e}, ensure_ascii=False,
                                                                separators=(",", ":")) + "\n" for e in entries))

        def msg(kind, content, **more):
            return {"type": kind, "message": {"content": content}, **more}
        say("aaaaaaaa-1", str(self.dir), msg("user", "做协作系统<system-reminder>暗</system-reminder>"), {"type": "ai-title", "aiTitle": "新 协作/系统"},
            msg("assistant", [{"type": "text", "text": "做到第二步"}, {"type": "tool_use", "input": "工具入参"}]),
            msg("user", [{"type": "tool_result", "content": "密码在此"}]), msg("assistant", "子代理说", isSidechain=True))
        say("bbbbbbbb-1", str(self.dir / "子目录"), msg("user", "子目录的"))
        say("cccccccc-1", str(self.dir) + "乙", msg("user", "别的文件夹的"))
        r = self.go('import glob\nd = json.loads(sys.argv[sys.argv.index("--settings") + 1])["permissions"]["additionalDirectories"][0]\n'
                    'print(json.dumps({"is_error": False, "total_cost_usd": 0, "result": '
                    'json.dumps({os.path.basename(f): open(f).read() for f in glob.glob(d + "/*")})}))')
        got = json.loads(r["text"])
        self.assertEqual(sorted(n[10:] for n in got), ["_新_协作_系统_aaaaaaaa.md", "_无标题_bbbbbbbb.md"])
        body = "".join(got.values())
        for w in ("做协作系统", "做到第二步", "子目录的"):
            self.assertIn(w, body)
        for w in ("暗", "工具入参", "密码在此", "子代理说", "别的文件夹的"):
            self.assertNotIn(w, body)
        self.assertIn("共 2 个", self.arg("--append-system-prompt"))

    def test_text_is_verbatim(self):
        for t in ("/Users/me/a.txt 看一下", "!ls", "@b.txt 改错字", "  前后空格 \n第二行\n"):
            self.go(text=t)
            self.assertEqual(self.seen["stdin"], t)
        self.go(text="/init 是什么")  # 会被当成命令吞掉，前面垫一行
        self.assertEqual(self.seen["stdin"], "原话如下：\n/init 是什么")

    def test_failures(self):
        r = self.go('print(json.dumps({"is_error": True, "result": "额度用完", "total_cost_usd": 0})); sys.exit(1)')
        self.assertEqual((r["ok"], r["text"]), (False, "额度用完"))
        r = self.go('print("沙盒起不来", file=sys.stderr); sys.exit(3)')
        self.assertFalse(r["ok"])
        self.assertIn("沙盒起不来", r["text"])
        r = self.go('print(json.dumps({"is_error": True, "subtype": "error_max_turns", "total_cost_usd": 1}))')
        self.assertIn("error_max_turns", r["text"])
        self.cfg["claude_bin"] = "/没有/claude"
        with self.assertRaisesRegex(HubError, "claude_bin"):
            self.go()

    def test_timeout_kills_everything(self):
        self.cfg["task_timeout_sec"] = 2
        r = self.go(f'p = subprocess.Popen(["sleep", "60"]); open({str(self.root / "pid")!r}, "w").write(str(p.pid)); time.sleep(60)')
        self.assertFalse(r["ok"])
        self.assertIn("还没做完", r["text"])
        self.gone(int((self.root / "pid").read_text()))

    def test_leftover_background_is_killed(self):
        self.go(f'p = subprocess.Popen(["sleep", "60"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); '
                f'open({str(self.root / "pid")!r}, "w").write(str(p.pid)); {OK}')
        self.gone(int((self.root / "pid").read_text()))

    def gone(self, pid):
        for _ in range(20):
            if subprocess.run(["ps", "-p", str(pid)], stdout=subprocess.DEVNULL).returncode:
                return
            time.sleep(0.1)
        self.fail(f"进程 {pid} 还活着")

    def test_symlinks_refused(self):
        real, link = self.dir, self.root / "link"
        link.symlink_to(real)
        self.dir = link
        with self.assertRaisesRegex(HubError, "软链接"):
            self.go()
        self.dir = real
        # 干活会话把交付目录换成指向外面的链接，想让后台程序把外面的文件发出去
        with self.assertRaisesRegex(HubError, "软链接"):
            self.go(f'os.rmdir({str(self.out)!r}); os.symlink({str(self.data)!r}, {str(self.out)!r}); {OK}', out_dir=str(self.out))

    def test_to_desktop(self):
        reg = self.root / "reg/a/b"
        reg.mkdir(parents=True)
        (self.root / "act.py").write_text(
            f'open({str(reg / "local_1.json")!r}, "w").write(json.dumps({{"cliSessionId": sys.argv[-1]}})) if sys.argv[-1] == "s1" else print("不行")')
        self.bin.write_text(FAKE.replace("sys.stdin.read()", "sys.stdin.isatty()"))
        with mock.patch.object(run, "DESKTOP_DIR", self.root / "reg"), mock.patch.object(run, "DESKTOP_WAIT", 3), \
                mock.patch.object(core, "load_config", return_value=self.cfg):
            run.to_desktop("s1", str(self.dir))
            seen = json.loads((self.root / "seen.json").read_text())
            self.assertEqual((seen["argv"], seen["stdin"]), (["--desktop", "--resume", "s1"], True))
            with self.assertRaisesRegex(HubError, "没有登记这个会话.*不行"):
                run.to_desktop("s2", str(self.dir))


if __name__ == "__main__":
    unittest.main()
