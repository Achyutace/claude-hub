import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub.core import HubError  # noqa: E402
from hub.lease import Lease  # noqa: E402

HB, STEPDOWN, TAKEOVER = 60, 120, 180


class Node:
    def __init__(self, name):
        self.name = name
        self.lease = None  # None = 进程已杀
        self.plugged = True
        self.super_ok = True
        self.next_beat = 0


class Sim:
    def __init__(self, names, delay=lambda: 0):
        self.t = 0
        self.order = list(names)
        self.delay = delay
        self.queue = []   # (到达时刻, 发送者, 接收者, is_super, super_ok)
        self.events = []  # (时刻, 节点, "become"/"step_down")
        self.sent = {}    # 节点 -> 最近一次真正发出心跳的时刻
        self.nodes = {n: Node(n) for n in names}
        for n in names:
            self.start(n)

    def clock(self):
        return self.t

    def start(self, name):
        node = self.nodes[name]
        node.lease = Lease(name, self.order, HB, STEPDOWN, TAKEOVER, self.clock)
        node.next_beat = self.t + 1

    def kill(self, name):
        self.nodes[name].lease = None

    def unplug(self, name):
        self.nodes[name].plugged = False

    def plug(self, name):
        self.nodes[name].plugged = True

    def broadcast(self, node):
        if not node.plugged:
            return
        self.sent[node.name] = self.t
        for other in self.nodes.values():
            if other.lease is not None and other.plugged:
                self.queue.append((self.t + self.delay(), node.name, other.name,
                                   node.lease.is_super, node.super_ok))
        self.deliver()

    def deliver(self):
        due = [m for m in self.queue if m[0] <= self.t]
        self.queue = [m for m in self.queue if m[0] > self.t]
        for _, src, dst, is_super, super_ok in due:
            node = self.nodes[dst]
            if node.lease is not None and node.plugged:
                node.lease.seen(src, is_super, super_ok)

    def step(self):
        self.t += 1
        self.deliver()
        for node in self.nodes.values():
            if node.lease is not None and self.t >= node.next_beat:
                node.next_beat += HB
                self.broadcast(node)
        for node in self.nodes.values():
            if node.lease is None:
                continue
            event = node.lease.tick()
            if event:
                self.events.append((self.t, node.name, event))
                if event == "become":
                    self.broadcast(node)

    def run(self, seconds):
        for _ in range(seconds):
            self.step()

    def supers(self):
        return [n.name for n in self.nodes.values() if n.lease is not None and n.lease.is_super]

    def when(self, name, event, after=0):
        for t, n, e in self.events:
            if n == name and e == event and t > after:
                return t
        return None


class LeaseSimTest(unittest.TestCase):
    def started(self):
        sim = Sim(["a", "b", "c"])
        sim.run(400)
        self.assertEqual(sim.supers(), ["a"])
        return sim

    def stays(self, sim, expected, seconds=1000):
        for _ in range(seconds):
            sim.step()
            self.assertEqual(sim.supers(), expected, f"t={sim.t}")

    def test_simultaneous_start(self):
        sim = Sim(["a", "b", "c"])
        self.stays(sim, [], TAKEOVER - 1)
        sim.run(1)
        self.stays(sim, ["a"])
        self.assertEqual([e[1:] for e in sim.events], [("a", "become")])

    def test_killed_incumbent(self):
        sim = self.started()
        t0 = sim.sent["a"]
        sim.kill("a")
        sim.run(600)
        self.assertEqual(sim.supers(), ["b"])
        self.assertEqual(sim.when("b", "become"), t0 + TAKEOVER + HB)
        self.assertIsNone(sim.when("c", "become"))

    def test_unplugged_incumbent_steps_down_first(self):
        sim = self.started()
        sim.unplug("a")
        sim.run(600)
        down, up = sim.when("a", "step_down"), sim.when("b", "become")
        self.assertLess(down, up)
        self.assertEqual(sim.supers(), ["b"])
        sim.plug("a")
        self.stays(sim, ["b"])
        self.assertEqual(sim.nodes["a"].lease.current(), "b")

    def test_echo_before_tick_after_sleep(self):
        sim = self.started()
        lease = sim.nodes["a"].lease
        sim.t += 600  # 整机休眠：醒来后回声先于 tick 到达
        lease.seen("a", True, True)
        self.assertFalse(lease.is_super)
        self.assertEqual(lease.tick(), "step_down")
        self.assertIsNone(lease.tick())

    def test_restarted_original_does_not_reclaim(self):
        sim = self.started()
        sim.kill("a")
        sim.run(600)
        sim.start("a")
        self.stays(sim, ["b"])

    def test_two_drop_one_by_one(self):
        sim = self.started()
        sim.unplug("a")
        sim.run(600)
        sim.kill("b")
        sim.run(600)
        self.assertEqual(sim.supers(), ["c"])
        sim.plug("a")
        self.stays(sim, ["c"])
        sim.start("b")
        self.stays(sim, ["c"])

    def test_broken_later_ranked_incumbent_replaced(self):
        sim = self.started()
        sim.kill("a")
        sim.run(600)
        sim.start("a")
        sim.run(600)
        sim.nodes["b"].super_ok = False
        sim.run(2 * HB)
        self.assertEqual(sim.supers(), ["a"])
        self.assertLessEqual(sim.when("a", "become", 400), sim.when("b", "step_down"))
        self.stays(sim, ["a"])

    def test_broken_first_ranked_incumbent_replaced(self):
        sim = self.started()
        t = sim.t
        sim.nodes["a"].super_ok = False
        sim.run(3 * HB)
        self.assertIsNotNone(sim.when("b", "become", t))
        self.assertIsNone(sim.when("c", "become", t))
        # 坏现任听到自己报「不可用」的回声，又看到别人有效在任，就自己退位
        sim.run(2 * HB)
        self.assertEqual(sim.supers(), ["b"])
        self.assertLessEqual(sim.when("b", "become", t), sim.when("a", "step_down", t))
        sim.nodes["a"].super_ok = True
        self.stays(sim, ["b"])

    def test_one_broken_beat_while_starting_is_tolerated(self):
        # 刚接任时 super 对话还在启动，头一条心跳报不可用，下一条恢复：不该被顶掉
        sim = self.started()
        sim.kill("a")
        sim.run(600)
        self.assertEqual(sim.supers(), ["b"])
        sim.start("a")
        sim.run(600)
        t = sim.t
        sim.nodes["b"].super_ok = False
        sim.run(HB)
        sim.nodes["b"].super_ok = True
        for _ in range(600):
            sim.step()
            self.assertEqual(sim.supers(), ["b"], f"t={sim.t}")
        self.assertIsNone(sim.when("a", "become", t))

    def test_cannot_serve(self):
        sim = Sim(["a", "b", "c"])
        sim.nodes["a"].lease.can_serve = False
        sim.run(TAKEOVER + HB)
        self.stays(sim, ["b"])
        self.assertIsNone(sim.when("a", "become"))

    def test_double_super_later_steps_down(self):
        sim = self.started()
        sim.nodes["c"].lease._super = True
        sim.run(HB + 2)
        self.assertEqual(sim.supers(), ["a"])
        self.assertIsNotNone(sim.when("c", "step_down"))

    def test_no_echo_never_takes_over(self):
        now = [0]
        lease = Lease("b", ["a", "b"], HB, STEPDOWN, TAKEOVER, lambda: now[0])
        for now[0] in range(1, 3000):
            if now[0] % HB == 0:
                lease.seen("a", False, True)
            self.assertIsNone(lease.tick())
        self.assertFalse(lease.is_super)

    def test_first_echo_late_listens_again(self):
        now = [0]
        lease = Lease("a", ["a", "b"], HB, STEPDOWN, TAKEOVER, lambda: now[0])
        now[0] = 1000
        lease.seen("a", False, True)
        self.assertIsNone(lease.tick())

    def test_random(self):
        for seed in range(40):
            with self.subTest(seed=seed):
                self.random_run(seed)

    def random_run(self, seed):
        rng = random.Random(seed)
        names = ["a", "b", "c", "d"][:rng.choice([3, 4])]
        sim = Sim(names, delay=lambda: rng.randint(0, 2))
        streak = 0
        for _ in range(6000):
            if rng.random() < 0.01:
                node = sim.nodes[rng.choice(names)]
                if node.lease is None:
                    sim.start(node.name)
                elif not node.plugged:
                    sim.plug(node.name)
                elif rng.random() < 0.5:
                    sim.kill(node.name)
                else:
                    sim.unplug(node.name)
            sim.step()
            connected = [n for n in sim.supers() if sim.nodes[n].plugged]
            streak = streak + 1 if len(connected) > 1 else 0
            self.assertLessEqual(streak, 2 * HB, f"t={sim.t}")
        for name in names:
            sim.plug(name)
            if sim.nodes[name].lease is None:
                sim.start(name)
        sim.run(TAKEOVER * 3)
        final = sim.supers()
        self.assertEqual(len(final), 1)
        self.stays(sim, final, 1500)


class LeaseApiTest(unittest.TestCase):
    def test_bad_arguments(self):
        for args in (("x", ["a"], 60, 120, 180), ("a", ["a"], 0, 120, 180),
                     ("a", ["a"], 60, -1, 180), ("a", ["a"], 60, 120, 0),
                     ("a", ["a"], 60, 180, 180), ("a", ["a"], 60, 200, 180)):
            with self.subTest(args=args), self.assertRaises(HubError):
                Lease(*args, now=lambda: 0)
        with self.assertRaises(HubError):
            Lease("a", ["a"], 60, 120, 180, lambda: 0).seen("z", False, True)

    def test_offline_and_current(self):
        now = [0]
        lease = Lease("b", ["a", "b", "c"], HB, STEPDOWN, TAKEOVER, lambda: now[0])
        self.assertIsNone(lease.current())
        now[0] = TAKEOVER - 1
        self.assertEqual(lease.offline(), [])
        now[0] = TAKEOVER
        self.assertEqual(lease.offline(), ["a", "c"])
        lease.seen("c", True, True)
        self.assertEqual((lease.current(), lease.offline()), ("c", ["a"]))
        now[0] += 1
        lease.seen("a", True, True)
        self.assertEqual((lease.current(), lease.offline()), ("a", []))
        lease.seen("a", True, False)
        self.assertEqual(lease.current(), "c")
        lease.seen("c", False, True)
        self.assertIsNone(lease.current())
        lease.seen("c", True, True)
        now[0] += TAKEOVER
        self.assertEqual((lease.current(), lease.offline()), ("c", []))
        now[0] += 1
        self.assertEqual((lease.current(), lease.offline()), (None, ["a", "c"]))


if __name__ == "__main__":
    unittest.main()
