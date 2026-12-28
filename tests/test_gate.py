import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from hub import core, gate  # noqa: E402


def load(name):
    spec = importlib.util.spec_from_file_location(f"approver_{name}", ROOT / "approvers" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dialog = load("dialog")
pizhezi = load("pizhezi")
TEXT = '引号 " \' \\ 和\n换行"; do shell script "echo x'
REQ = {"id": "t1", "from": "bob", "text": TEXT, "folder": "/tmp/f", "model": "sonnet", "timeout": 5}


class Tmp(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)

    def script(self, body):
        p = self.dir / "fake.py"
        p.write_text("import sys, json, os, time, subprocess\n" + body)
        return str(p)


class GateTest(Tmp):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(core, "HOME", self.dir)
        p.start()
        self.addCleanup(p.stop)

    def ask(self, body=None, cmd=None, timeout=5):
        cfg = {k: t() for k, t in core.CONFIG_KEYS.items()}
        cfg["approval_cmd"] = cmd or [sys.executable, self.script(body)]
        (self.dir / "config.json").write_text(json.dumps(cfg))
        return gate.ask({"id": "t1", "peer": "bob", "text": TEXT}, "/tmp/f", "sonnet", timeout)

    def test_results(self):
        for code, want in [(0, "approved"), (1, "rejected"), (2, "timeout")]:
            self.assertEqual(self.ask(f"sys.exit({code})"), want)

    def test_stdin(self):
        out = self.dir / "in"
        self.ask(f"open({str(out)!r}, 'w').write(sys.stdin.read())")
        raw = out.read_text()
        self.assertEqual(raw.count("\n"), 1)
        self.assertEqual(json.loads(raw), REQ)

    def test_bad_code(self):
        with self.assertRaises(core.HubError) as c:
            self.ask("sys.stderr.write('a' * 600 + 'END'); sys.exit(7)")
        self.assertIn("7", str(c.exception))
        self.assertIn("END", str(c.exception))
        self.assertNotIn("a" * 498, str(c.exception))

    def test_kill_group(self):
        pidfile = self.dir / "pid"
        body = ("c = subprocess.Popen(['sleep', '60'])\n"
                f"open({str(pidfile)!r}, 'w').write(str(c.pid))\n"
                "time.sleep(60)")
        with mock.patch.object(gate, "GRACE", 2), self.assertRaises(core.HubError):
            self.ask(body, timeout=0)
        pid = int(pidfile.read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail("孙进程还活着")

    def test_missing_command(self):
        with self.assertRaises(core.HubError):
            self.ask(cmd=[str(self.dir / "nope")])


class DialogTest(unittest.TestCase):
    def run_main(self, stdout="", code=0, err="", req=REQ):
        done = subprocess.CompletedProcess([], code, stdout, err)
        with mock.patch.object(dialog.subprocess, "run", return_value=done) as run, \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(req))), \
                mock.patch.object(sys, "stderr", io.StringIO()) as se:
            rc = dialog.main()
        return rc, run.call_args[0][0], se.getvalue()

    def test_results(self):
        for out, want in [("批准\n", 0), ("驳回\n", 1), ("timeout\n", 2)]:
            self.assertEqual(self.run_main(out)[0], want)

    def test_error(self):
        rc, _, err = self.run_main(code=1, err="boom")
        self.assertEqual(rc, 3)
        self.assertIn("boom", err)

    def test_argv(self):
        argv = self.run_main("驳回")[1]
        self.assertEqual(argv[:3], ["osascript", "-e", dialog.SCRIPT])
        self.assertIn(TEXT, argv[3])
        for s in ("bob", "/tmp/f", "sonnet"):
            self.assertIn(s, argv[3])
        self.assertEqual(argv[4], "5")
        self.assertNotIn("tell application", dialog.SCRIPT)

    def test_truncate(self):
        msg = self.run_main("驳回", req=dict(REQ, text="字" * 1500))[1][3]
        self.assertIn("共 1500 字，已截断", msg)
        self.assertEqual(msg.count("字" * 1200), 1)
        self.assertNotIn("字" * 1201, msg)


class PizheziTest(Tmp):
    def call(self, body, req=REQ, env=False):
        path = self.script(body)
        cmd = [sys.executable, str(ROOT / "approvers" / "pizhezi.py")]
        environ = {k: v for k, v in os.environ.items() if k != "PIZHEZI_ASK_OWNER"}
        if env:
            environ["PIZHEZI_ASK_OWNER"] = path
        else:
            cmd += ["--script", path]
        return subprocess.run(cmd, input=json.dumps(req).encode(), env=environ, capture_output=True)

    def test_results(self):
        for body, want in [("sys.exit(0)", 0),
                           ("print('已发奏折', file=sys.stderr); sys.exit('驳回：所有者驳回')", 1),
                           ("sys.exit('超时未批示，视为没批准')", 2)]:
            self.assertEqual(self.call(body).returncode, want, body)
        self.assertEqual(self.call("sys.exit(0)", env=True).returncode, 0)

    def test_errors(self):
        for body in ("sys.exit('验签坏了')", "print('驳回', file=sys.stderr); sys.exit(2)"):
            p = self.call(body)
            self.assertEqual(p.returncode, 3, body)
            self.assertIn(body.split("'")[1], p.stderr.decode())

    def test_no_script(self):
        environ = {k: v for k, v in os.environ.items() if k != "PIZHEZI_ASK_OWNER"}
        p = subprocess.run([sys.executable, str(ROOT / "approvers" / "pizhezi.py")], input=b"{}",
                           env=environ, capture_output=True)
        self.assertEqual(p.returncode, 3)

    def test_long_text(self):
        out = self.dir / "argv"
        p = self.call(f"open({str(out)!r}, 'w').write(json.dumps(sys.argv[1:]))", req=dict(REQ, text="汉" * 3000))
        self.assertEqual(p.returncode, 0, p.stderr)
        argv = json.loads(out.read_text())
        args = dict(zip(argv[1::2], argv[2::2]))
        self.assertEqual(argv[0], "request")
        self.assertLessEqual(len(args["--action"]), 60)
        detail = args["--detail"]
        self.assertLessEqual(len(detail.encode()), 2400)
        self.assertGreater(len(detail.encode()), 2300)
        self.assertNotIn("\ufffd", detail)
        self.assertRegex(detail, r"共 \d+ 字，已截断")
        for s in ("/tmp/f", "sonnet", "汉汉"):
            self.assertIn(s, detail)
        self.assertEqual(args["--ttl"], "5")


if __name__ == "__main__":
    unittest.main()
