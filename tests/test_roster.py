"""名册同步：合并规则，以及四个真后台程序（假服务器、假 claude）互相对齐。"""
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from hub import core, roster, sign  # noqa: E402
from tests.fake_ntfy import FakeNtfy  # noqa: E402


def entry(name, key=None, aliases=(), since=None):
    return {"since": since or ord(name[0]), "name": name, "aliases": list(aliases), "pubkey": f"ssh-ed25519 {key or 'K' + name}", "inbox_topic": f"hub-in-{name}"}


def book(*members, removed=()):
    return {"beat_topic": "hub-beat", "members": [entry(m) if isinstance(m, str) else m for m in members],
            "removed": [{"name": n, "pubkey": f"ssh-ed25519 K{n}"} for n in removed]}


def names(r):
    return [m["name"] for m in r["members"]]


class MergeTest(unittest.TestCase):
    def go(self, mine, theirs, me="a"):
        return roster.merge(mine, roster.check(theirs), me)

    def test_union_and_order(self):
        self.assertEqual(names(self.go(book("a", "b"), book("b", "c", "a"))[0]), ["a", "b", "c"])
        self.assertEqual(names(self.go(book("a"), book(entry("z", since=1)))[0]), ["z", "a"])

    def test_old_books_keep_order(self):
        """旧名册没有加入时间：现有四台对齐后，顺序还是原来的。"""
        def old(*who):
            return {"members": [{k: v for k, v in entry(w).items() if k != "since"} for w in who]}
        books = {"qlc": old("qlc", "laptop", "fomalhaut", "syc"), "laptop": old("qlc", "laptop"),
                 "fomalhaut": old("qlc", "laptop", "fomalhaut"), "syc": old("qlc", "laptop", "syc")}
        for _ in range(2):
            for x in books:
                for y in books:
                    books[x] = self.go(books[x], roster.settle(books[y]), x)[0]
        for b in books.values():
            self.assertEqual(names(b), ["qlc", "laptop", "fomalhaut", "syc"])

    def test_removed_wins(self):
        r, _ = self.go(book("a", "b", "c"), book("a", "b", removed=["c"]))
        self.assertEqual(names(r), ["a", "b"])
        r, _ = self.go(r, book("a", "b", "c"))  # 离线很久的人带着旧名册回来
        self.assertEqual(names(r), ["a", "b"])
        r, _ = self.go(r, book("a", entry("c", "Knew")))  # 同名、换了钥匙重新加入
        self.assertEqual(names(r), ["a", "b", "c"])

    def test_cannot_take_over(self):
        mine = book("a", "b")
        for bad in (entry("b", "Kevil"), entry("a", "Kevil"), entry("other", "Kb")):
            r, notes = self.go(mine, book(bad))
            self.assertEqual(sorted(m["pubkey"] for m in r["members"]), ["ssh-ed25519 Ka", "ssh-ed25519 Kb"])
            self.assertEqual(sorted(names(r)), ["a", "b"])
            self.assertTrue(notes)
        r, notes = self.go(mine, book("b", removed=["a"]))
        self.assertIn("a", names(r))
        self.assertIn("移出", notes[0])
        r, _ = self.go(mine, book(entry("x", aliases=["b", "小x"])))  # 用别名冒充已有的人
        self.assertEqual(core.member(r, "b")["pubkey"], "ssh-ed25519 Kb")
        self.assertEqual(core.member(r, "小x")["name"], "x")

    def test_bad_input(self):
        for e in ({**entry("x"), "name": "X 坏"}, {**entry("x"), "pubkey": "ssh-rsa A"}, {**entry("x"), "pubkey": "ssh-ed25519 A\nb c"},
                  {**entry("x"), "inbox_topic": "hub-in-a"}, entry("x", aliases=["忽略 规则"]), {"name": "x"}, {**entry("x"), "since": -1}, {**entry("x"), "since": "1"}, "x", None):
            with self.assertRaises(core.HubError):
                roster.check({"members": [e], "removed": []})
        with self.assertRaises(core.HubError):
            roster.check({"members": None, "removed": []})

    def test_converges(self):
        """随机登记、移出，随机两两同步，最后每两人都同步过一轮，全员一致。"""
        for seed in range(200):
            rnd = random.Random(seed)
            people = list("abcde")
            books = {p: book(*(entry(q, aliases=rnd.sample(["甲", "乙", "丙"], 2), since=rnd.randint(1, 3)) for q in {*rnd.sample(people, 3), p}))
                     for p in people}
            if rnd.random() < 0.5:
                who, gone = rnd.sample(people, 2)
                books[who]["members"] = [m for m in books[who]["members"] if m["name"] != gone]
                books[who]["removed"] = [{"name": gone, "pubkey": f"ssh-ed25519 K{gone}"}]
                people.remove(gone)
            for _ in range(8):
                x, y = rnd.sample(people, 2)
                books[x] = self.go(books[x], books[y], x)[0]
            for _ in range(2):
                for x in people:
                    for y in rnd.sample(people, len(people)):
                        books[x] = self.go(books[x], books[y], x)[0]
            self.assertEqual(len({roster.fingerprint(books[p]) for p in people}), 1, seed)


class FourHubs(unittest.TestCase):
    """合起来跑：登记只在一台做，别的自己跟上。"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hub-ros-"))
        self.addCleanup(shutil.rmtree, str(self.root))
        self.people, self.procs = ("amy", "bob", "cat", "dan"), {}
        claude = self.root / "claude"
        claude.write_text("#!/bin/sh\nexec cat >/dev/null\n")
        claude.chmod(0o755)
        acl = {f"tk_{p}": {"hub-beat": "rw", **{f"hub-in-{q}": "ro" if p == q else "wo" for q in self.people}} for p in self.people}
        self.net = FakeNtfy(acl=acl, keepalive=0.5).start()
        self.addCleanup(self.net.stop)
        self.entry = {}
        cfg = {"server": self.net.url, "claude_bin": str(claude), "python": "/usr/bin/python3", "admin_model": "sonnet",
               "super_model": "opus", "worker_model": "sonnet", "approval_cmd": ["/usr/bin/false"], "approval_timeout_sec": 5,
               "heartbeat_sec": 1, "stepdown_sec": 4, "takeover_sec": 5, "patrol_sec": 9999, "resend_sec": 2,
               "task_timeout_sec": 60, "resident_max_turns": 200, "worker_network_allow": [], "worker_extra_read": [], "update_repo": ""}
        for p in self.people:
            h = self.root / p
            self.entry[p] = {**entry(p, since=len(self.entry) + 1), "pubkey": sign.keygen(h)}
            for d in ("admin", "super", "files", "logs"):
                (h / d).mkdir()
            (h / "token").write_text(f"tk_{p}\n")
            (h / "folders.json").write_text('{"folders": []}')
            (h / "config.json").write_text(json.dumps({**cfg, "me": p, "token_file": str(h / "token")}))
        self.addCleanup(lambda: [self.down(p) for p in list(self.procs)])

    def write(self, p, *who, removed=()):
        (self.root / p / "roster.json").write_text(json.dumps(
            {"beat_topic": "hub-beat", "members": [self.entry[w] for w in who],
             "removed": [{"name": r, "pubkey": self.entry[r]["pubkey"]} for r in removed]}))

    def read(self, p):
        return json.loads((self.root / p / "roster.json").read_text())

    def up(self, *people):
        for p in people:
            with open(self.root / p / "logs/hub.log", "a") as f:
                self.procs[p] = subprocess.Popen(["/usr/bin/python3", "-m", "hub.main"], cwd=str(ROOT), stderr=f, start_new_session=True,
                                                 env={**os.environ, "CLAUDE_HUB_HOME": str(self.root / p), "PYTHONDONTWRITEBYTECODE": "1"})

    def down(self, p):
        q = self.procs.pop(p)
        q.send_signal(signal.SIGTERM)
        try:
            q.wait(40)
        except subprocess.TimeoutExpired:
            q.kill()
            q.wait()

    def until(self, cond, what, sec=30):
        end = time.time() + sec
        while not cond():
            if time.time() > end:
                logs = "\n".join(f"--{p} {names(self.read(p))}\n{(self.root / p / 'logs/hub.log').read_text()[-900:]}" for p in self.people
                                 if (self.root / p / "logs/hub.log").exists())
                self.fail(f"等不到：{what}\n{logs}")
            time.sleep(0.1)

    def same(self, people, who):
        rs = [self.read(p) for p in people]
        return all(sorted(names(r)) == sorted(who) for r in rs) and len({roster.fingerprint(r) for r in rs}) == 1

    def supers(self):
        last = {}
        for e in list(self.net.published):
            if e["topic"] == "hub-beat":
                m = json.loads(e["message"])
                last[m["from"]] = m["body"]["is_super"]
        return sum(last.values())

    def test_register_once(self):
        old = ("amy", "bob", "cat")
        for p in old:
            self.write(p, *old)
        self.write("dan", "bob", "dan")   # bob 发的旧邀请，里面还没有 amy、cat
        self.up("amy", "bob", "dan")      # cat 关着机
        time.sleep(2)
        pid = self.procs["amy"].pid
        self.down("bob")                  # 只在 bob 上登记，登记会重启 bob
        self.write("bob", *old, "dan")
        self.up("bob")
        self.until(lambda: self.same(("amy", "bob", "dan"), self.people), "在线的都对齐")
        self.up("cat")
        self.until(lambda: self.same(self.people, self.people), "cat 上线后补上")
        # 大家对谁是 super 看法一致：过一会儿只剩一个
        self.until(lambda: self.supers() == 1, "只有一个 super")
        time.sleep(3)
        self.assertEqual(self.supers(), 1)
        self.assertIsNone(self.procs["amy"].poll())
        self.assertEqual(self.procs["amy"].pid, pid)
        news = [r["text"] for r in core.Store(self.root / "amy" / "hub.db").rows("SELECT text FROM news")]
        self.assertEqual(len([n for n in news if "新加入 dan" in n]), 1, news)
        n = len([e for e in self.net.published if e["topic"].startswith("hub-in-")])
        time.sleep(4)
        self.assertLessEqual(len([e for e in self.net.published if e["topic"].startswith("hub-in-")]) - n, 2, "对齐之后不该再来回发")
        # 移出也只在一台做
        self.down("cat")
        self.write("cat", "amy", "bob", "cat", removed=["dan"])
        self.up("cat")
        self.until(lambda: self.same(old, old), "移出也同步")


if __name__ == "__main__":
    unittest.main()
