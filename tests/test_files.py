import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from hub import core, files, ntfy
from hub.core import HubError
from tests.fake_ntfy import FakeNtfy

CROC = Path.home() / "bin" / "croc"


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name).resolve()
        self.home, self.dest = self.tmp / "hub", self.tmp / "收件"
        self.home.mkdir()
        self.patch(core, "HOME", self.home)
        self.s = FakeNtfy().start()
        self.addCleanup(self.s.stop)
        (self.home / "token").write_text("tk_test")
        cfg = {k: t() for k, t in core.CONFIG_KEYS.items()}
        cfg.update(server=self.s.url, token_file=str(self.home / "token"), me="甲")
        (self.home / "config.json").write_text(json.dumps(cfg))
        member = {"name": "乙", "aliases": [], "pubkey": "x", "inbox_topic": "in-b"}
        (self.home / "roster.json").write_text(json.dumps({"beat_topic": "beat", "members": [member]}))

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def src(self, name="a.txt", data=b"hello"):
        p = self.tmp / name
        p.write_bytes(data)
        return p

    def fails(self, fn, text):
        with self.assertRaises(HubError) as c:
            fn()
        self.assertIn(text, str(c.exception))

    def left(self):
        return sorted(p.name for p in self.dest.iterdir())


class NtfyCarrierTest(Base):
    def test_roundtrip_chinese_and_duplicates(self):
        src = self.src("中文 报告.tar.gz", os.urandom(100000))
        ref = files.put(src, "乙")
        self.assertEqual((ref["via"], ref["name"], ref["size"]), ("ntfy", src.name, 100000))
        self.assertEqual(json.loads(json.dumps(ref)), ref)
        self.assertEqual((self.s.published[-1]["topic"], self.s.published[-1]["tags"]), ("in-b", ["hub-file"]))
        a, b = files.get(ref, self.dest), files.get(ref, self.dest)
        self.assertEqual((a.name, b.name), ("中文 报告.tar.gz", "中文 报告.tar (2).gz"))
        self.assertEqual(b.read_bytes(), src.read_bytes())
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(self.left()), 2)

    def test_duplicate_suffix_and_empty_file(self):
        ref = files.put(self.src("a.txt", b""), "乙")
        self.assertEqual([files.get(ref, self.dest).name for _ in range(3)], ["a.txt", "a (2).txt", "a (3).txt"])

    def test_malicious_names(self):
        ref = files.put(self.src(), "乙")
        cases = {"../../x": "x", "/etc/passwd": "passwd", "..\\x": "x (2)", "": "file", "..": "file (2)",
                 ".": "file (3)", "a/": "file (4)", ".bashrc": "_.bashrc", "b\x00\n\x1b.txt": "b.txt"}
        for bad, good in cases.items():
            got = files.get(dict(ref, name=bad), self.dest)
            self.assertEqual((got.parent, got.name), (self.dest, good), repr(bad))
        long = dict(ref, name="长" * 300 + ".pdf")
        for _ in range(2):
            name = files.get(long, self.dest).name
            self.assertLessEqual(len(name.encode()), 200)
            self.assertTrue(name.endswith(".pdf"), name)

    def test_existing_symlink_not_followed(self):
        ref = files.put(self.src(), "乙")
        self.dest.mkdir()
        (self.dest / "a.txt").symlink_to(self.tmp / "victim")
        self.assertEqual(files.get(ref, self.dest).name, "a (2).txt")
        self.assertFalse((self.tmp / "victim").exists())

    def test_bad_content_leaves_nothing(self):
        ref = files.put(self.src(), "乙")
        for change, text in (({"sha256": "0" * 64}, "sha256 不对"), ({"size": 6}, "大小不对"), ({"size": 4}, "字节大")):
            self.fails(lambda: files.get(dict(ref, **change), self.dest), text)
            self.assertEqual(self.left(), [])

    def test_expired(self):
        ref = files.put(self.src(), "乙")
        self.s.forget()
        self.fails(lambda: files.get(ref, self.dest), "附件已过期或不存在，请对方重发")
        self.assertEqual(self.left(), [])

    def test_bad_refs(self):
        ref = files.put(self.src(), "乙")
        self.fails(lambda: files.get(dict(ref, via="鸽子"), self.dest), "不认识的传输方式")
        for k in ref:
            self.fails(lambda: files.get({x: v for x, v in ref.items() if x != k}, self.dest), k)
        for bad in ({"size": "5"}, {"size": True}, {"name": 1}, {"url": None}, {"via": []}):
            self.fails(lambda: files.get(dict(ref, **bad), self.dest), next(iter(bad)))
        self.fails(lambda: files.get("x", self.dest), "字典")

    def test_rejects_non_regular(self):
        link = self.tmp / "link"
        link.symlink_to(self.src())
        for p in (link, self.tmp):
            self.fails(lambda: files.put(p, "乙"), "不是普通文件")
        self.fails(lambda: files.put(self.tmp / "没有", "乙"), "读不了")
        self.assertEqual(self.s.published, [])

    def test_missing_croc_config(self):
        self.patch(ntfy, "MAX_FILE", 4)
        self.fails(lambda: files.put(self.src(), "乙"), "超过 20M 的文件需要先配置 croc.json")


def free_ports(n):
    """找一段连续的空闲高位端口。"""
    for base in range(47400, 60000, n):
        socks = []
        try:
            for port in range(base, base + n):
                socks.append(socket.socket())
                socks[-1].bind(("127.0.0.1", port))
            return list(range(base, base + n))
        except OSError:
            continue
        finally:
            for s in socks:
                s.close()
    raise RuntimeError("找不到空闲端口")


@unittest.skipUnless(os.access(CROC, os.X_OK), f"本机没有 {CROC}，croc 传输没有测到")
class CrocCarrierTest(Base):
    def setUp(self):
        super().setUp()
        # croc 的设置目录指到临时处；写好版本检查缓存，免得它联网查新版本
        conf = self.tmp / "croc-conf"
        conf.mkdir()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        (conf / "version-check.json").write_text(json.dumps({"checked_at": now, "latest_version": "0.0.0"}))
        p = mock.patch.dict(os.environ, {"CROC_CONFIG_DIR": str(conf)})
        p.start()
        self.addCleanup(p.stop)
        ports = free_ports(5)
        relay = subprocess.Popen([str(CROC), "--pass", "test-relay-pass", "relay", "--host", "127.0.0.1",
                                  "--ports", ",".join(map(str, ports))],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_relay, relay)
        self.wait(lambda: self.listening(ports), "中继没起来")
        (self.home / "croc.json").write_text(json.dumps(
            {"bin": str(CROC), "relay": f"127.0.0.1:{ports[0]}", "relay_pass": "test-relay-pass"}))
        self.patch(ntfy, "MAX_FILE", 4)
        self.addCleanup(self.stop_parks)  # 后登记先执行：在删临时目录之前

    def stop_relay(self, relay):
        relay.terminate()
        relay.wait(10)

    def listening(self, ports):
        try:
            for port in ports:
                socket.create_connection(("127.0.0.1", port), 1).close()
            return True
        except OSError:
            return False

    def wait(self, cond, what, sec=30):
        end = time.time() + sec
        while not cond():
            self.assertLess(time.time(), end, what)
            time.sleep(0.1)

    def parks(self):
        """本用例起的后台发送端（命令行里带本用例的临时目录）。"""
        r = subprocess.run(["pgrep", "-f", f"hub.files park {self.home}"], stdout=subprocess.PIPE)
        return [int(x) for x in r.stdout.split()]

    def stop_parks(self):
        for pid in self.parks():
            os.kill(pid, 15)
        self.wait(lambda: not self.parks(), "后台发送端没退出")

    def outgoing(self):
        return list((self.home / "files" / "outgoing").glob("*.json"))

    def test_roundtrip(self):
        src = self.src("大 文件.bin", os.urandom(3 * 1024 * 1024))
        start = time.time()
        ref = files.put(src, "乙")
        self.assertLess(time.time() - start, 5, "put 不能阻塞等对方")
        self.assertEqual(ref["via"], "croc")
        self.assertRegex(ref["code"], r"^\d{4}-[0-9a-f]{32}$")
        self.assertNotIn("test-relay-pass", json.dumps(ref))
        params = self.outgoing()
        self.assertEqual([p.stat().st_mode & 0o777 for p in params], [0o600])
        self.wait(self.parks, "后台发送端没起来")
        ps = subprocess.run(["ps", "-axww", "-o", "command"], stdout=subprocess.PIPE).stdout.decode("utf-8", "replace")
        self.assertNotIn(ref["code"].split("-")[1], ps)
        got = files.get(ref, self.dest)
        self.assertEqual((got.name, got.read_bytes()), (src.name, src.read_bytes()))
        self.assertEqual(self.left(), [src.name])
        self.wait(lambda: not self.outgoing() and not self.parks(), "发送端没收尾")
        log = (self.home / "logs" / "croc.log").read_text()
        self.assertIn("发送成功", log)
        self.assertNotIn(ref["code"].split("-")[1], log)
        self.assertNotIn("test-relay-pass", log)

    def test_nobody_sending(self):
        self.patch(files, "STALL_SEC", 2)
        ref = {"via": "croc", "name": "a", "size": 5, "sha256": "0" * 64, "code": "1234-" + "ab" * 16}
        self.fails(lambda: files.get(ref, self.dest), "对方没在线或中继不通")
        self.assertEqual(self.left(), [])

    def test_park_expires(self):
        self.patch(files, "PARK_SEC", 3)
        self.patch(files, "RETRY_SEC", 1)
        params = self.tmp / "p.json"
        params.write_text(json.dumps({"path": str(self.src()), "code": "4321-" + "cd" * 16,
                                      "deadline": time.time() + 3}))
        files.park(params)
        self.assertFalse(params.exists())


if __name__ == "__main__":
    unittest.main()
