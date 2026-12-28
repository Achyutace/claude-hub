import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("CLAUDE_HUB_HOME", tempfile.mkdtemp(prefix="hub-test-"))
from hub import bus as busmod  # noqa: E402
from hub import core, sign  # noqa: E402
from hub.bus import Bus  # noqa: E402
from tests.fake_ntfy import FakeNtfy  # noqa: E402


class Person:
    """一个人的数据目录。core.HOME 是全局的，签名时按发送人切换钥匙。"""

    def __init__(self, root: Path, name: str):
        self.name, self.home, self.got, self.boom = name, root / name, [], 0
        self.pub = sign.keygen(self.home)
        (self.home / "token").write_text(f"tk_{name}\n")

    def up(self, server: str, roster: dict, resend=1) -> "Person":
        cfg = {"me": self.name, "server": server, "token_file": str(self.home / "token"), "resend_sec": resend}
        self.store = core.Store(self.home / "hub.db")
        self.bus = Bus(cfg, roster, self.store, self.on_msg)
        self.bus.start()
        return self

    def on_msg(self, m):
        if self.boom:
            self.boom -= 1
            raise RuntimeError("上层故意出错")
        self.got.append(m)

    def bodies(self, type_="task"):
        return [m["body"]["text"] for m in self.got if m["type"] == type_]


class BusTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hub-bus-"))
        self.addCleanup(shutil.rmtree, str(self.root))
        real, backoff, home = sign.sign, busmod.BACKOFF, core.HOME
        homes = {}

        def sign_as(m):
            core.HOME = homes[m["from"]]
            try:
                return real(m)
            finally:
                core.HOME = self.root
        core.HOME, busmod.BACKOFF, sign.sign = self.root, (0.2,), sign_as
        self.a, self.b, self.c = (Person(self.root, n) for n in ("alice", "bob", "eve"))
        homes.update({p.name: p.home for p in (self.a, self.b, self.c)})
        self.roster = {"beat_topic": "hub-beat", "members": [
            {"name": p.name, "aliases": [], "pubkey": p.pub, "inbox_topic": f"hub-in-{p.name}"} for p in (self.a, self.b, self.c)]}
        acl = {f"tk_{p.name}": {"hub-beat": "rw", **{f"hub-in-{q.name}": "ro" if p is q else "wo" for q in (self.a, self.b, self.c)}}
               for p in (self.a, self.b, self.c)}
        self.s = FakeNtfy(acl=acl, keepalive=0.5).start()

        def restore():
            for p in (self.a, self.b, self.c):
                if hasattr(p, "bus"):
                    p.bus.stop()
            self.s.stop()
            core.HOME, busmod.BACKOFF, sign.sign = home, backoff, real
        self.addCleanup(restore)

    def up(self, *people, **kw):
        for p in people:
            p.up(self.s.url, self.roster, **kw)

    def until(self, cond, what, sec=8):
        end = time.time() + sec
        while not cond():
            self.assertLess(time.time(), end, f"等不到：{what}")
            time.sleep(0.02)

    def task(self, text, frm="alice", to="bob"):
        return core.make_msg("task", frm, to, {"text": text, "files": []})

    def acked(self, p, m):
        return p.store.one("SELECT acked FROM msgs WHERE id=?", (m["id"],))["acked"] == 1

    def test_round_trip_and_ack(self):
        self.up(self.a, self.b)
        m = self.task("写一下 😀\n第二行")
        self.a.bus.send(m)
        self.until(lambda: self.b.bodies() and self.acked(self.a, m), "收到并回执")
        self.assertEqual(self.b.bodies(), ["写一下 😀\n第二行"])
        self.until(lambda: any(x["type"] == "ack" for x in self.a.got), "上层知道有回执")
        time.sleep(1.5)  # 超过重发间隔：已回执的不再发
        self.assertEqual(len([e for e in self.s.published if e["topic"] == "hub-in-bob"]), 1)
        self.assertTrue(self.a.bus.connected())

    def test_receiver_offline_then_comes_up(self):
        self.up(self.a)
        for i in range(3):
            self.a.bus.send(self.task(f"第 {i} 件"))
        time.sleep(0.5)
        self.up(self.b)
        self.until(lambda: len(self.b.bodies()) == 3, "上线后补收")
        self.assertEqual(self.b.bodies(), ["第 0 件", "第 1 件", "第 2 件"])

    def test_cache_expired_still_delivered(self):
        self.up(self.a)
        m = self.task("过了 48 小时")
        self.a.bus.send(m)
        self.until(lambda: self.s.published, "发出")
        self.s.forget()
        self.up(self.b)
        self.until(lambda: self.b.bodies() == ["过了 48 小时"], "靠重发收到")

    def test_server_down_then_back(self):
        self.up(self.a, self.b)
        self.until(lambda: self.a.bus.connected() and self.b.bus.connected(), "连上")
        self.s.stop()
        self.until(lambda: not self.b.bus.connected(), "发现断线")
        t = time.time()
        self.a.bus.send(self.task("断网时派的"))
        self.assertLess(time.time() - t, 0.5, "send 不能等网络")
        time.sleep(0.5)
        self.s.start()
        self.until(lambda: self.b.bodies() == ["断网时派的"], "恢复后送到")

    def test_publish_errors_retry(self):
        self.up(self.a, self.b)
        self.s.fail(3, 500)
        self.a.bus.send(self.task("x"))
        self.until(lambda: self.b.bodies() == ["x"], "重试后送到")

    def test_duplicate_acked_again_but_handled_once(self):
        self.up(self.a, self.b)
        m = self.task("只做一次")
        self.a.bus.send(m)
        self.until(lambda: self.acked(self.a, m), "回执")
        raw = self.a.store.one("SELECT raw FROM msgs WHERE id=?", (m["id"],))["raw"]
        acks = lambda: len([e for e in self.s.published if e["topic"] == "hub-in-alice"])  # noqa: E731
        n = acks()
        self.b.bus._last_ack.clear()
        self.s.inject("hub-in-bob", raw)
        self.until(lambda: acks() == n + 1, "重复的再回一次执")
        self.s.inject("hub-in-bob", raw)
        time.sleep(0.5)
        self.assertEqual((acks(), self.b.bodies()), (n + 1, ["只做一次"]))

    def test_restart_does_not_repeat(self):
        self.up(self.a, self.b)
        self.a.bus.send(self.task("一"))
        self.until(lambda: self.b.bodies() == ["一"], "收到")
        self.b.bus.stop()
        self.a.bus.send(self.task("二"))
        self.up(self.b)
        self.until(lambda: self.b.bodies() == ["一", "二"], "重启后只收新的")
        time.sleep(0.5)
        self.assertEqual(self.b.bodies(), ["一", "二"])

    def test_long_message_via_attachment(self):
        self.up(self.a, self.b)
        text = "很长的任务。" * 5000
        self.a.bus.send(self.task(text))
        self.until(lambda: self.b.bodies() == [text], "长消息")
        self.assertIn("attachment", self.s.published[0])

    def test_file_events_ignored(self):
        self.up(self.a, self.b)
        f = self.root / "f"
        f.write_bytes(b"x")
        self.a.bus.net.attach("hub-in-bob", f, "hub-file")
        self.a.bus.send(self.task("后面的"))
        self.until(lambda: self.b.bodies() == ["后面的"], "收到")
        self.assertEqual(self.b.store.rows("SELECT * FROM events WHERE kind IN ('drop','error')"), [])

    def test_forged_and_broken_messages_dropped(self):
        self.up(self.b)
        good = sign.sign(self.task("真的"))
        eve = sign.sign(self.task("冒名", frm="eve"))
        bad = [{**good, "body": {"text": "改过", "files": []}}, {**eve, "from": "alice"}, self.task("没签名"),
               sign.sign(self.task("发给别人的", to="eve")), {"v": 1}, [1], "不是 JSON",
               sign.sign(core.make_msg("beat", "alice", "bob", {"admin_ok": True, "is_super": True, "super_ok": True})),
               sign.sign({**self.task("x"), "type": "ack", "body": {"ref": ["怪东西"]}})]
        for m in bad:
            self.s.inject("hub-in-bob", m if isinstance(m, str) else json.dumps(m, ensure_ascii=False))
        self.s.inject("hub-in-bob", json.dumps(good, ensure_ascii=False))
        self.until(lambda: self.b.bodies() == ["真的"], "坏消息不挡后面的")
        self.assertEqual(len(self.b.got), 1)
        self.assertEqual(self.b.store.one("SELECT COUNT(*) n FROM events WHERE kind IN ('drop','error')")["n"], len(bad))

    def test_beat_echo_not_stored_not_replayed(self):
        self.up(self.a, self.b)
        self.until(lambda: self.a.bus.connected() and self.b.bus.connected(), "连上")
        self.until(lambda: self.s.subscribers() == 2, "订阅")
        self.a.bus.beat(core.make_msg("beat", "alice", "*", {"admin_ok": True, "is_super": True, "super_ok": True}))
        self.until(lambda: len(self.a.got) == 1 and len(self.b.got) == 1, "自己和对方都听到")
        self.up(self.c)
        time.sleep(0.5)
        self.assertEqual(self.c.got, [])
        self.assertEqual(self.a.store.rows("SELECT * FROM msgs"), [])
        self.s.stop()
        self.a.bus.beat(core.make_msg("beat", "alice", "*", {"admin_ok": True, "is_super": True, "super_ok": True}))  # 不抛
        self.s.start()

    def test_handler_error_retried_and_reported(self):
        self.b.boom = 1
        self.up(self.a, self.b)
        m = self.task("第一次会出错")
        self.a.bus.send(m)
        self.until(lambda: self.b.store.one("SELECT tries FROM msgs WHERE id=? AND tries=1", (m["id"],)), "出错一次")
        self.assertTrue(self.b.store.rows("SELECT * FROM news"))
        self.b.store.run("UPDATE msgs SET last_try=1 WHERE id=?", (m["id"],))  # 不等 30 秒
        self.b.bus._kick.set()
        self.until(lambda: self.b.bodies() == ["第一次会出错"], "补交")

    def test_crash_between_store_and_handler(self):
        m = sign.sign(self.task("落盘后断电"))
        core.Store(self.b.home / "hub.db").add_msg("in", m)
        self.up(self.b)
        self.until(lambda: self.b.bodies() == ["落盘后断电"], "启动时补交")

    def test_refused_does_not_block_others(self):
        self.s.acl["tk_alice"]["hub-in-eve"] = ""
        self.up(self.a, self.b, resend=60)
        self.a.bus.send(self.task("到不了", to="eve"))
        self.a.bus.send(self.task("能到"))
        self.until(lambda: self.b.bodies() == ["能到"], "别人的不受影响")
        self.assertIn("eve", self.a.store.one("SELECT text FROM news")["text"])

    def test_bad_token_reported_once(self):
        (self.b.home / "token").write_text("wrong")
        self.up(self.b)
        self.until(lambda: self.b.store.rows("SELECT * FROM news"), "告诉主人")
        time.sleep(0.8)
        self.assertEqual(len(self.b.store.rows("SELECT * FROM news")), 1)
        self.assertFalse(self.b.bus.connected())

    def test_wrong_use_raises(self):
        self.up(self.a)
        for m in (self.task("自己", to="alice"), self.task("冒名", frm="bob", to="eve"), self.task("没这人", to="nobody")):
            with self.assertRaises(core.HubError):
                self.a.bus.send(m)
        self.assertEqual(self.a.store.rows("SELECT * FROM msgs"), [])

    def test_stop_is_quick(self):
        self.up(self.a)
        self.until(self.a.bus.connected, "连上")
        t = time.time()
        self.a.bus.stop()
        self.assertLess(time.time() - t, 3)


if __name__ == "__main__":
    unittest.main()
