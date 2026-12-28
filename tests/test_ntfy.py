import tempfile
import threading
import time
import unittest
from pathlib import Path

from hub.ntfy import Client, NtfyError
from tests.fake_ntfy import FakeNtfy


class NtfyTest(unittest.TestCase):
    def setUp(self):
        self.s = FakeNtfy(acl={"a": {"in-a": "ro", "in-b": "wo", "beat": "rw"}, "b": {"in-b": "ro", "in-a": "wo", "beat": "rw"}},
                          keepalive=0.2).start()
        self.a, self.b = Client(self.s.url, "a"), Client(self.s.url, "b")
        self.addCleanup(self.s.stop)

    def take(self, stream, n):
        got = []
        for e in stream:
            if e["event"] == "message":
                got.append(e["message"])
                if len(got) == n:
                    stream.close()
                    return got

    def test_publish_and_resume(self):
        self.a.publish("in-b", "一".encode())
        self.a.publish("in-b", "不缓存".encode(), {"Cache": "no"})
        self.assertEqual(self.take(self.b.stream(["in-b", "beat"], "all", 5), 1), ["一"])
        st = self.b.stream(["in-b", "beat"], str(int(time.time()) + 5), 5)
        threading.Timer(0.3, lambda: self.a.publish("beat", b"live", {"Cache": "no"})).start()
        self.assertEqual(self.take(st, 1), ["live"])

    def test_acl(self):
        for fn, code in ((lambda: self.a.publish("in-a", b"x"), 403), (lambda: self.a.stream(["in-b"], "all", 5), 403),
                         (lambda: Client(self.s.url, "nobody").publish("in-b", b"x"), 401)):
            with self.assertRaises(NtfyError) as c:
                fn()
            self.assertEqual(c.exception.status, code)

    def test_attachment(self):
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d, "src"), Path(d, "dst")
            src.write_bytes(b"\x00\xff" * 50000)
            ev = self.a.attach("in-b", src, "hub-file")
            self.assertEqual(ev["tags"], ["hub-file"])
            self.b.download(ev["attachment"]["url"], dst, 100000)
            self.assertEqual(dst.read_bytes(), src.read_bytes())
            self.s.forget()
            with self.assertRaises(NtfyError) as c:
                self.b.download(ev["attachment"]["url"], dst, 100000)
            self.assertEqual(c.exception.status, 404)

    def test_close_from_other_thread(self):
        st = self.b.stream(["in-b"], "all", 30)
        threading.Timer(0.3, st.close).start()
        t = time.time()
        with self.assertRaises(NtfyError):
            for _ in st:
                pass
        self.assertLess(time.time() - t, 2)

    def test_stop_and_restart_keeps_cache(self):
        st = self.b.stream(["in-b"], "all", 30)
        self.a.publish("in-b", b"kept")
        self.s.stop()
        with self.assertRaises(NtfyError):
            for _ in st:
                pass
        with self.assertRaises(NtfyError) as c:
            self.a.publish("in-b", b"x")
        self.assertIsNone(c.exception.status)
        self.s.start()
        self.assertEqual(self.take(self.b.stream(["in-b"], "all", 5), 1), ["kept"])


if __name__ == "__main__":
    unittest.main()
