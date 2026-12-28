"""server/setup.sh：用假的 ntfy 在临时目录里跑，不碰服务器。"""
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "server" / "setup.sh"

# 和真的 ntfy 一样，结果写到 stderr
FAKE = r'''#!/usr/bin/python3
import json, os, sys
path = os.environ["FAKE_STATE"]
s = json.load(open(path)) if os.path.exists(path) else {"calls": [], "users": [], "tokens": {}, "n": 0}
a = sys.argv[1:]
s["calls"].append(a)
code = 0
if a[:2] == ["user", "add"]:
    assert os.environ["NTFY_PASSWORD"]
    if a[-1] not in s["users"]:
        s["users"].append(a[-1])
elif a[:2] == ["token", "list"]:
    for t in s["tokens"].get(a[-1], []):
        print("- %s (claude-hub), never expires" % t, file=sys.stderr)
elif a[:2] == ["token", "add"]:
    s["n"] += 1
    t = "tk_secret%04d" % s["n"]
    s["tokens"].setdefault(a[-1], []).append(t)
    mode = os.environ.get("FAKE_TOKEN_ADD", "ok")
    if mode == "fail":
        print("boom " + t, file=sys.stderr)
        code = 1
    elif mode == "garbled":
        print("made " + t, file=sys.stderr)
    else:
        print("token %s created for user %s, never expires" % (t, a[-1]), file=sys.stderr)
json.dump(s, open(path, "w"))
sys.exit(code)
'''


class SetupTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        tmp = Path(d.name)
        (tmp / "bin").mkdir()
        (tmp / "bin" / "ntfy").write_text(FAKE)
        (tmp / "bin" / "ntfy").chmod(0o755)
        self.state_file = tmp / "state.json"
        self.tokens = tmp / "tokens"
        self.env = {"PATH": f"{tmp / 'bin'}:/usr/bin:/bin", "HUB_TOKEN_DIR": str(self.tokens),
                    "FAKE_STATE": str(self.state_file)}

    def run_setup(self, *names, ok=True, **env):
        p = subprocess.run(["/bin/bash", str(SCRIPT), *names], env={**self.env, **env},
                           capture_output=True, text=True)
        self.assertEqual(p.returncode == 0, ok, p.stderr)
        self.assertNotIn("tk_secret", p.stdout + p.stderr)
        return p

    def state(self):
        return json.loads(self.state_file.read_text())

    def access(self):
        return {tuple(c[1:]) for c in self.state()["calls"] if c[0] == "access"}

    def expected(self, names):
        out = {(f"hub-{u}", f"hub-in-{v}", "ro" if u == v else "wo") for u in names for v in names}
        return out | {(f"hub-{u}", "hub-beat", "rw") for u in names}

    def test_first_rerun_and_third(self):
        out = self.run_setup("alice", "bob").stdout
        self.assertIn("scp", out)
        self.assertEqual(self.state()["users"], ["hub-alice", "hub-bob"])
        self.assertEqual(self.access(), self.expected(["alice", "bob"]))
        self.assertEqual(stat.S_IMODE(self.tokens.stat().st_mode), 0o700)
        for n in ("alice", "bob"):
            self.assertEqual(stat.S_IMODE((self.tokens / n).stat().st_mode), 0o600)
            self.assertEqual((self.tokens / n).read_text().strip(), self.state()["tokens"][f"hub-{n}"][0])

        self.run_setup("alice", "bob")
        self.assertEqual(self.state()["n"], 2)

        self.run_setup("abc")
        self.assertEqual(self.state()["n"], 3)
        self.assertEqual(self.access(), self.expected(["alice", "bob", "abc"]))

    def test_stale_token_replaced(self):
        self.run_setup("alice")
        (self.tokens / "alice").write_text("tk_gone\n")
        self.run_setup("alice")
        self.assertEqual((self.tokens / "alice").read_text().strip(), self.state()["tokens"]["hub-alice"][1])

    def test_bad_names(self):
        for bad in ("Alice", "a b", "../x", "a" * 21, "", "中文"):
            self.assertIn("不合法", self.run_setup("ok", bad, ok=False).stderr)
        self.assertIn("至少一个", self.run_setup(ok=False).stderr)
        self.assertFalse(self.state_file.exists())

    def test_token_errors_do_not_leak(self):
        for mode, why in (("fail", "失败"), ("garbled", "取不到")):
            self.assertIn(why, self.run_setup("alice", ok=False, FAKE_TOKEN_ADD=mode).stderr)
            self.assertFalse((self.tokens / "alice").exists())

    def test_help(self):
        self.assertIn("用法", self.run_setup("--help").stdout)


if __name__ == "__main__":
    unittest.main()
