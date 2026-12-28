import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import hub
from hub import cli, core


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.tmp))
        for p in (mock.patch.object(core, "HOME", self.tmp),
                  mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "sess-1"}),
                  mock.patch.object(cli, "REPLY_POLL", 0.02),
                  mock.patch.object(cli, "WAIT_POLL", 0.02)):
            p.start()
            self.addCleanup(p.stop)
        self.store = core.Store()
        self.store.put("alive", time.time())

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def backend(self, fn):
        t = threading.Thread(target=fn, daemon=True)
        t.start()
        self.addCleanup(t.join, 3)

    def answer(self, reply, seen):
        def body():
            s = core.Store()
            end = time.time() + 3
            while time.time() < end:
                r = s.one("SELECT * FROM requests WHERE reply IS NULL")
                if r:
                    seen.append(r)
                    s.run("UPDATE requests SET reply=? WHERE id=?", (json.dumps(reply), r["id"]))
                    return
                time.sleep(0.01)
        self.backend(body)

    def requests(self):
        return self.store.rows("SELECT * FROM requests")

    def fake(self, name, **attrs):
        m = types.SimpleNamespace(**attrs)
        for p in (mock.patch.dict(sys.modules, {"hub." + name: m}),
                  mock.patch.object(hub, name, m, create=True)):
            p.start()
            self.addCleanup(p.stop)


class SendTest(Base):
    def test_codes(self):
        f = self.tmp / "a.txt"
        f.write_text("x")
        for code in (0, 1, 3):
            seen = []
            self.answer({"ok": code == 0, "code": code, "text": f"结果{code}"}, seen)
            got, out, _ = self.run_cli("send", "--to", "bob", "--msg", "a1", "--msg", "b2", "--file", str(f), "--sure")
            self.assertEqual((got, out), (code, f"结果{code}\n"))
            self.assertEqual(seen[0]["op"], "send")
            self.assertEqual(json.loads(seen[0]["args"]), {"session_id": "sess-1", "to": "bob",
                             "msg_ids": ["a1", "b2"], "files": [str(f)], "sure": True})
            self.assertEqual(self.requests(), [])

    def test_bad_code(self):
        self.answer({"ok": True, "code": "0", "text": "t"}, [])
        code, _, err = self.run_cli("send", "--to", "bob")
        self.assertEqual(code, 1)
        self.assertIn("整数", err)

    def test_no_session(self):
        del os.environ["CLAUDE_CODE_SESSION_ID"]
        code, _, err = self.run_cli("send", "--to", "bob")
        self.assertEqual(code, 1)
        self.assertIn("CLAUDE_CODE_SESSION_ID", err)
        self.assertEqual(self.requests(), [])

    def test_bad_file(self):
        code, _, err = self.run_cli("send", "--to", "bob", "--file", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("普通文件", err)

    def test_backend_down(self):
        self.store.put("alive", time.time() - 100)
        code, _, err = self.run_cli("send", "--to", "bob")
        self.assertEqual(code, 1)
        self.assertIn("没在运行", err)
        self.assertEqual(self.requests(), [])

    def test_backend_dies_while_waiting(self):
        with mock.patch.object(cli, "ALIVE_STALE", 0.2):
            self.store.put("alive", time.time())
            code, _, err = self.run_cli("send", "--to", "bob")
        self.assertEqual(code, 1)
        self.assertIn("中途停了", err)
        self.assertIn("hub tasks", err)
        self.assertEqual(self.requests(), [])

    def test_timeout(self):
        with mock.patch.object(cli, "REPLY_TIMEOUT", 0.1):
            code, _, err = self.run_cli("send", "--to", "bob")
        self.assertEqual(code, 1)
        self.assertIn("没有回复", err)
        self.assertEqual(self.requests(), [])


class AgainTest(Base):
    def test_prefix(self):
        self.store.add_task("abcd1111-x", "in", "bob", "甲", "approval_timeout")
        self.store.add_task("abcd2222-x", "in", "bob", "乙", "approval_timeout")
        self.store.add_task("abcd1111-y", "out", "bob", "丙", "sent")
        code, _, err = self.run_cli("again", "abcd")
        self.assertEqual(code, 1)
        self.assertIn("abcd1111-x", err)
        self.assertIn("abcd2222-x", err)
        self.assertIn("没有对应", self.run_cli("again", "zzzz")[2])
        self.assertIn("4 位", self.run_cli("again", "abc")[2])
        self.assertIn("没有对应", self.run_cli("again", "abc%")[2])
        self.assertEqual(self.requests(), [])
        seen = []
        self.answer({"ok": True, "code": 0, "text": "好"}, seen)
        self.assertEqual(self.run_cli("again", "abcd1")[0], 0)
        self.assertEqual((seen[0]["op"], json.loads(seen[0]["args"])), ("again", {"id": "abcd1111-x"}))


class WaitTest(Base):
    def test_wakes(self):
        def later():
            time.sleep(0.1)
            s = core.Store()
            s.tell("第一句")
        self.backend(later)
        code, out, _ = self.run_cli("wait")
        self.assertEqual(code, 0)
        self.assertEqual(out, "第一句\n（说完后请重新在后台运行 hub wait）\n")
        self.assertEqual(self.store.rows("SELECT * FROM news WHERE told=0"), [])

    def test_two_waits_no_repeat(self):
        for i in range(30):
            self.store.tell(f"话{i:02d}")
        out, codes = io.StringIO(), []
        ts = [threading.Thread(target=lambda: codes.append(cli.main(["wait"])), daemon=True) for _ in range(2)]
        with contextlib.redirect_stdout(out):
            for t in ts:
                t.start()
            time.sleep(0.2)
            self.store.tell("末尾")  # 没抢到的那个靠这句退出
            time.sleep(0.2)
            self.store.tell("再补一句")
            for t in ts:
                t.join(3)
        self.assertEqual(codes, [0, 0])
        said = [x for x in out.getvalue().splitlines() if not x.startswith("（")]
        self.assertEqual(len(said), len(set(said)))
        self.assertTrue({f"话{i:02d}" for i in range(30)} <= set(said))

    def test_print_failure_returns_claim(self):
        self.store.tell("话")
        broken = mock.Mock()
        broken.write.side_effect = BrokenPipeError("断了")
        with mock.patch.object(sys, "stdout", broken), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["wait"]), 1)
        self.assertEqual(len(self.store.rows("SELECT * FROM news WHERE told=0")), 1)

    def test_backend_down(self):
        self.store.put("alive", 0)
        code, _, err = self.run_cli("wait")
        self.assertEqual(code, 1)
        self.assertIn("没在运行", err)

    def test_backend_stops_while_waiting(self):
        with mock.patch.object(cli, "WAIT_GRACE", 0.2):
            code, _, err = self.run_cli("wait")
        self.assertEqual(code, 1)
        self.assertIn("停了超过", err)


class FoldersTest(Base):
    def test_subcommands(self):
        rows, calls = [], []
        self.fake("access", folders=lambda: rows,
                  open_folder=lambda p, rwx: (calls.append(("open", p, rwx)),
                                              rows.append({"path": p, "rwx": rwx, "auto": []})),
                  close_folder=lambda p: (calls.append(("close", p)), rows.clear()),
                  set_auto=lambda p, who, on: calls.append(("auto", p, who, on)))
        (self.tmp / "roster.json").write_text(json.dumps({"beat_topic": "b", "members": [
            {"name": "bob", "aliases": ["小波"], "pubkey": "k", "inbox_topic": "t"}]}))
        self.assertIn("没有对外开放任何文件夹", self.run_cli("folders")[1])
        with mock.patch("doctor.protected_folders", return_value="去系统设置里打开开关"):
            out = self.run_cli("folders", "open", "/w", "--rwx", "r")[1]
        self.assertIn("/w  r  免审批：无", out)
        self.assertIn("还差一步，要用户自己做：去系统设置里打开开关", out)
        self.assertEqual(self.run_cli("folders", "auto", "/w", "小波", "on")[0], 0)
        self.run_cli("folders", "auto", "/w", "bob", "off")
        code, _, err = self.run_cli("folders", "auto", "/w", "谁", "on")
        self.assertEqual(code, 1)
        self.assertIn("没有叫", err)
        self.assertIn("没有对外开放", self.run_cli("folders", "close", "/w")[1])
        self.assertEqual(calls, [("open", "/w", "r"), ("auto", "/w", "bob", True),
                                 ("auto", "/w", "bob", False), ("close", "/w")])


class ViewTest(Base):
    def test_said(self):
        self.fake("origin", said=lambda sid, limit: [{"id": "0123456789", "ts": 0, "text": "长" * 70 + "\n第二行"}])
        code, out, _ = self.run_cli("said", "--limit", "3")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("01234567  "))
        self.assertTrue(out.endswith("  " + "长" * 60 + "\n"))

    def test_tasks(self):
        self.store.add_task("11112222-a", "in", "bob", "原文\n第二行", "running")
        self.store.add_task("33334444-b", "out", "bob", "另一件", "怪状态")
        self.store.set_task("33334444-b", result="结果首行\n其余")
        _, out, _ = self.run_cli("tasks")
        self.assertIn("11112222  收到  bob  进行中  原文\n", out)
        self.assertIn("33334444  发出  bob  怪状态  另一件\n    结果首行\n", out)
        self.assertNotIn("第二行", out)

    def test_status(self):
        with mock.patch.object(core, "load_config", lambda: {"me": "alice"}):
            self.store.add_task("a", "in", "bob", "x", "running")
            self.store.add_task("b", "out", "bob", "x", "done")
            self.store.add_msg("out", core.make_msg("task", "alice", "bob", {"text": "x", "files": []}))
            self.store.add_msg("out", core.make_msg("ack", "alice", "bob", {"ref": "a"}))
            self.store.tell("话")
            self.store.put("status", ["附一", "附二"])
            code, out, _ = self.run_cli("status")
            self.assertEqual(code, 0)
            for part in ("在运行", "本机：alice", "进行中的任务：1（进行中 1）", "回执的消息：1", "新话：1", "附一\n附二"):
                self.assertIn(part, out)
            self.store.put("alive", 0)
            code, out, _ = self.run_cli("status")
        self.assertEqual(code, 1)
        self.assertIn("没在运行", out)


if __name__ == "__main__":
    unittest.main()
