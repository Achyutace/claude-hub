"""常驻对话的测试。用一个假的 claude 脚本模拟各种死法，不花额度。

假 claude 每收到一条消息就读工作目录里的 mode 文件决定怎么表现；每次启动往 spawns 文件追加一行。
"""
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TMP = tempfile.mkdtemp(prefix="hub-resident-test-")
os.environ["CLAUDE_HUB_HOME"] = TMP

from hub import core, resident  # noqa: E402
from hub.core import HubError  # noqa: E402
from hub.resident import Resident, parse_json  # noqa: E402

FAKE = r'''#!/usr/bin/python3
import json, os, sys, time
args = sys.argv[1:]
with open("spawns", "a") as f:
    f.write(json.dumps({"args": args, "env": sorted(os.environ), "pid": os.getpid()}) + "\n")
def mode():
    try:
        return open("mode").read().strip()
    except OSError:
        return "echo"
if mode() == "die_at_start":
    print("fake: 没有登录", flush=True); sys.exit(7)
n = 0
cost = 0.0
def result(text, err=False):
    global cost
    cost += 0.01
    print(json.dumps({"type": "result", "subtype": "error" if err else "success", "is_error": err,
                      "result": text, "total_cost_usd": cost}, ensure_ascii=False), flush=True)
for line in sys.stdin:
    n += 1
    text = json.loads(line)["message"]["content"]
    with open("heard", "a") as f:
        f.write(json.dumps(text, ensure_ascii=False) + "\n")
    m = mode()
    print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
    if m == "die":
        print("fake: 我要死了", flush=True); sys.exit(3)
    elif m == "die_once":
        open("mode", "w").write("echo"); sys.exit(3)
    elif m == "hang":
        time.sleep(3600)
    elif m == "slow_once":
        open("mode", "w").write("echo"); time.sleep(1.5); result("慢回答:" + text)
    elif m == "garbage":
        print("这一行不是 JSON", flush=True); print("{坏掉的 json", flush=True); print("[1,2]", flush=True)
        result("echo:" + text)
    elif m == "error":
        result("API Error: overloaded", err=True)
    elif m == "badjson_once":
        open("mode", "w").write("json"); result("我觉得应该是这样，没有 JSON")
    elif m == "badjson":
        result("就是不给 JSON")
    elif m == "json":
        result('```json\n{"a": 1, "b": "x"}\n```')
    else:
        result("echo:" + text)
'''


def tearDownModule():
    path = os.path.realpath(TMP)
    assert path.startswith(os.path.realpath(tempfile.gettempdir()) + os.sep) and "hub-resident-test-" in path, path
    shutil.rmtree(path)


class ResidentTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.bin = self.dir / "fake-claude"
        self.bin.write_text(FAKE)
        self.bin.chmod(self.bin.stat().st_mode | stat.S_IXUSR)
        self.cwd = self.dir / "cwd"
        self.cwd.mkdir()
        self.handovers = 0
        for name, value in (("START_GRACE_SEC", 1.0), ("WATCH_SEC", 0.2), ("REVIVE_RETRY_SEC", 0.5)):
            p = mock.patch.object(resident, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.made = []

    def tearDown(self):
        for r in self.made:
            r.stop()

    def make(self, max_turns=50, handover=True, bin_=None):
        def handover_text():
            self.handovers += 1
            return "【台账】近期没事"
        r = Resident("admin", "sonnet", "系统提示词", self.cwd, [str(self.cwd), "/tmp/日志"], max_turns,
                     claude_bin=str(bin_ or self.bin), handover=handover_text if handover else None)
        self.made.append(r)
        return r

    def mode(self, m):
        (self.cwd / "mode").write_text(m)

    def spawns(self):
        return [json.loads(x) for x in (self.cwd / "spawns").read_text().splitlines()]

    def heard(self):
        return [json.loads(x) for x in (self.cwd / "heard").read_text().splitlines()]

    # ---------- 正常 ----------
    def test_ask_keeps_one_process(self):
        r = self.make()
        self.assertFalse(r.alive())
        r.start()
        self.assertTrue(r.alive())
        self.assertEqual(r.ask("一"), "echo:一")
        self.assertEqual(r.ask("二\n带换行和\"引号\""), "echo:二\n带换行和\"引号\"")
        self.assertEqual(len(self.spawns()), 1)
        self.assertAlmostEqual(r.cost(), 0.02)
        r.stop()
        self.assertFalse(r.alive())

    def test_command_and_env(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "不该带过去"
        self.addCleanup(os.environ.pop, "CLAUDE_CODE_SESSION_ID")
        r = self.make()
        r.start()
        r.ask("在吗")  # 等到它答话，才能保证启动记录已经写下
        s = self.spawns()[0]
        args = s["args"]
        self.assertEqual(args[0], "-p")
        self.assertNotIn("--bg", args)
        self.assertEqual(args[args.index("--tools") + 1], "Read,Grep,Glob")
        self.assertEqual(args[args.index("--model") + 1], "sonnet")
        self.assertEqual(args[args.index("--system-prompt") + 1], "系统提示词")
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
        perms = json.loads(args[args.index("--settings") + 1])["permissions"]
        self.assertEqual(perms["allow"], [f"Read(//{str(self.cwd).lstrip('/')}/**)", "Read(//tmp/日志/**)"])
        self.assertTrue(any("/keys/" in d for d in perms["deny"]))
        self.assertFalse([k for k in s["env"] if k.startswith("CLAUDE")], s["env"])

    def test_not_started(self):
        with self.assertRaises(HubError):
            self.make().ask("x")

    def test_start_twice(self):
        r = self.make()
        r.start()
        with self.assertRaises(HubError):
            r.start()

    # ---------- 起不来 ----------
    def test_missing_binary(self):
        r = self.make(bin_=self.dir / "没有这个程序")
        with self.assertRaises(HubError) as cm:
            r.start()
        self.assertIn("没有这个程序", str(cm.exception))
        self.assertFalse(r.alive())

    def test_dies_at_start(self):
        self.mode("die_at_start")
        r = self.make()
        with self.assertRaises(HubError) as cm:
            r.start()
        self.assertIn("没有登录", str(cm.exception))   # 遗言要带出来
        self.assertIn("7", str(cm.exception))
        self.assertFalse(r.alive())

    def test_missing_cwd(self):
        shutil.rmtree(str(self.cwd))
        with self.assertRaises(HubError):
            self.make().start()

    # ---------- 进程被杀 ----------
    def test_killed_while_idle_is_revived_by_watchdog(self):
        r = self.make()
        r.start()
        self.assertEqual(r.ask("一"), "echo:一")
        os.kill(self.spawns()[0]["pid"], 9)
        deadline = time.time() + 5
        while time.time() < deadline and (len(self.spawns()) < 2 or not r.alive()):
            time.sleep(0.05)
        self.assertTrue(r.alive())
        self.assertEqual(len(self.spawns()), 2)
        self.assertEqual(r.ask("二"), "echo:二")   # 会等看门线程把台账喂完
        self.assertEqual(r.generation, 2)
        self.assertEqual(self.handovers, 1)
        self.assertEqual(self.heard(), ["一", "【台账】近期没事", "二"])
        self.assertAlmostEqual(r.cost(), 0.01 + 0.02)  # 前一代花的钱不能丢

    def test_killed_while_idle_then_asked_immediately(self):
        with mock.patch.object(resident, "WATCH_SEC", 60):  # 看门线程来不及，由 ask 自己发现
            r = self.make()
            r.start()
            os.kill(self.spawns()[0]["pid"], 9)
            time.sleep(0.2)
            self.assertFalse(r.alive())
            self.assertEqual(r.ask("二"), "echo:二")
            self.assertEqual(self.handovers, 1)
            self.assertTrue(r.alive())

    def test_dies_mid_question_then_retried_once(self):
        r = self.make()
        r.start()
        self.mode("die_once")
        self.assertEqual(r.ask("问题"), "echo:问题")
        self.assertEqual(self.heard(), ["问题", "【台账】近期没事", "问题"])
        self.assertEqual(len(self.spawns()), 2)

    def test_keeps_dying(self):
        with mock.patch.object(resident, "WATCH_SEC", 60):
            r = self.make(handover=False)
            r.start()
            self.mode("die")
            with self.assertRaises(HubError) as cm:
                r.ask("问题")
            self.assertIn("我要死了", str(cm.exception))
            self.assertFalse(r.alive())
            self.assertEqual(len(self.spawns()), 2)     # 只重试一次，不无限重启
            self.mode("echo")
            self.assertEqual(r.ask("好了吗"), "echo:好了吗")  # 之后还能救回来

    def test_handover_fails(self):
        with mock.patch.object(resident, "WATCH_SEC", 60):
            r = self.make()
            r.start()
            self.mode("die")
            os.kill(self.spawns()[0]["pid"], 9)
            time.sleep(0.2)
            with self.assertRaises(HubError) as cm:
                r.ask("问题")
            self.assertIn("换代失败", str(cm.exception))
            self.assertFalse(r.alive())

    def test_watchdog_keeps_trying(self):
        r = self.make()
        r.start()
        self.mode("die_at_start")
        os.kill(self.spawns()[0]["pid"], 9)
        time.sleep(2.5)
        self.assertFalse(r.alive())
        self.mode("echo")
        deadline = time.time() + 5
        while time.time() < deadline and not r.alive():
            time.sleep(0.05)
        self.assertTrue(r.alive())
        self.assertEqual(r.ask("回来了"), "echo:回来了")

    # ---------- 卡死 ----------
    def test_hang_twice_then_renew(self):
        r = self.make()
        r.start()
        self.mode("hang")
        for _ in range(2):
            with self.assertRaises(HubError) as cm:
                r.ask("卡住", timeout=0.4)
            self.assertIn("没有回答", str(cm.exception))
        self.assertEqual(len(self.spawns()), 1)
        self.mode("echo")
        self.assertEqual(r.ask("第三问", timeout=5), "echo:第三问")
        self.assertEqual(len(self.spawns()), 2)   # 连续两次超时后换了新对话
        self.assertEqual(self.handovers, 1)

    def test_late_answer_is_not_mistaken_for_next(self):
        r = self.make()
        r.start()
        self.mode("slow_once")
        with self.assertRaises(HubError):
            r.ask("慢问题", timeout=0.4)
        # 迟到的「慢回答」必须被丢掉，不能当成下一问的回答
        self.assertEqual(r.ask("快问题", timeout=5), "echo:快问题")
        self.assertEqual(r.ask("再一问", timeout=5), "echo:再一问")
        self.assertEqual(len(self.spawns()), 1)

    # ---------- 输出不是 JSON、报错 ----------
    def test_garbage_lines_skipped(self):
        r = self.make()
        r.start()
        self.mode("garbage")
        self.assertEqual(r.ask("一"), "echo:一")
        self.assertEqual(r.ask("二"), "echo:二")

    def test_error_result_raises(self):
        r = self.make()
        r.start()
        self.mode("error")
        with self.assertRaises(HubError) as cm:
            r.ask("一")
        self.assertIn("overloaded", str(cm.exception))
        self.assertTrue(r.alive())

    # ---------- 轮数到上限 ----------
    def test_max_turns_renews_with_handover(self):
        r = self.make(max_turns=3)
        r.start()
        for i in range(7):
            self.assertEqual(r.ask(f"q{i}"), f"echo:q{i}")
        # 第一代 3 问；之后每代「台账 + 2 问」
        self.assertEqual(self.heard(), ["q0", "q1", "q2", "【台账】近期没事", "q3", "q4",
                                        "【台账】近期没事", "q5", "q6"])
        self.assertEqual(len(self.spawns()), 3)
        self.assertAlmostEqual(r.cost(), 0.09)

    def test_bad_max_turns(self):
        with self.assertRaises(HubError):
            self.make(max_turns=0)

    # ---------- ask_json ----------
    def test_ask_json_ok(self):
        r = self.make()
        r.start()
        self.mode("json")
        self.assertEqual(r.ask_json("x", {"a", "b"}), {"a": 1, "b": "x"})
        self.assertEqual(len(self.heard()), 1)

    def test_ask_json_follow_up_once(self):
        r = self.make()
        r.start()
        self.mode("badjson_once")
        self.assertEqual(r.ask_json("x", {"a", "b"}), {"a": 1, "b": "x"})
        heard = self.heard()
        self.assertEqual(len(heard), 2)
        self.assertTrue(heard[1].startswith("【格式】"))

    def test_ask_json_missing_key_then_fail(self):
        r = self.make()
        r.start()
        self.mode("json")
        with self.assertRaises(HubError) as cm:
            r.ask_json("x", {"a", "c"})
        self.assertIn("c", str(cm.exception))
        self.assertEqual(len(self.heard()), 2)   # 只追问一次

    def test_ask_json_never_json(self):
        r = self.make()
        r.start()
        self.mode("badjson")
        with self.assertRaises(HubError):
            r.ask_json("x", {"a"})

    def test_parse_json(self):
        self.assertEqual(parse_json('{"a":1}', {"a"}), {"a": 1})
        self.assertEqual(parse_json('好的：{"a":{"b":2}} 以上', {"a"}), {"a": {"b": 2}})
        for bad in ("没有", "[1]", '{"a":', '{"b":1}', '"a"'):
            with self.assertRaises(ValueError, msg=bad):
                parse_json(bad, {"a"})

    # ---------- 并发与停止 ----------
    def test_serial_under_threads(self):
        r = self.make()
        r.start()
        out, errs = {}, []

        def worker(i):
            try:
                out[i] = r.ask(f"t{i}")
            except Exception as e:  # noqa: BLE001
                errs.append(e)
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        self.assertEqual(errs, [])
        self.assertEqual(out, {i: f"echo:t{i}" for i in range(12)})   # 回答不串
        self.assertEqual(len(self.spawns()), 1)

    def test_stop_during_ask(self):
        r = self.make()
        r.start()
        self.mode("hang")
        box = []

        def worker():
            try:
                r.ask("卡住", timeout=30)
            except HubError as e:
                box.append(str(e))
        t = threading.Thread(target=worker)
        t.start()
        time.sleep(0.4)
        t0 = time.time()
        r.stop()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertLess(time.time() - t0, 3)
        self.assertEqual(len(box), 1)
        self.assertIn("停下", box[0])
        self.assertEqual(len(self.spawns()), 1)   # 停下时不许又拉起一个
        time.sleep(0.6)
        self.assertFalse(r.alive())
        self.assertEqual(len(self.spawns()), 1)

    def test_stop_without_start(self):
        self.make().stop()


if __name__ == "__main__":
    unittest.main()
