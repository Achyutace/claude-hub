"""跟着 super admin 更新：谁该动、只动一次、落后太久才说。"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hub import core, main  # noqa: E402


class VersionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.hub = main.Hub.__new__(main.Hub)
        self.hub.store = core.Store(Path(tmp.name) / "hub.db")
        self.hub.version, self.kicks = [100, "b"], 0
        self.hub.bg = lambda what, fn, *a: setattr(self, "kicks", self.kicks + 1)

    def news(self):
        return [r["text"] for r in self.hub.store.rows("SELECT text FROM news")]

    def test_follow_once(self):
        for ver, want in (([100, "b"], 0), ([90, "a"], 0), (None, 0), ([110, "c"], 1), ([110, "c"], 1), ([120, "d"], 2)):
            self.hub.follow_version("amy", ver, False)
            self.assertEqual(self.kicks, want, ver)
        self.assertEqual(self.news(), [])
        self.hub.follow_version("bob", [130, "e"], True)  # super 见到更新的，自己也更新
        self.assertEqual(self.kicks, 3)

    def test_lag(self):
        with mock.patch.object(main.time, "time", lambda: self.now):
            self.now = 1000.0
            self.hub.follow_version("bob", [90, "a"], True)
            self.hub.follow_version("old", None, True)
            self.now += 86000
            self.hub.follow_version("bob", [90, "a"], True)
            self.assertEqual(self.news(), [])
            self.now += 1000
            for _ in range(3):
                self.hub.follow_version("bob", [100, "b"], True)  # 跟上了，不说
                self.hub.follow_version("old", None, True)
            self.assertEqual(len(self.news()), 1)
            self.assertIn("old", self.news()[0])

    def test_start_updater(self):
        done = subprocess.CompletedProcess([], 1, "", "没有这个任务")
        with mock.patch.object(main.subprocess, "run", return_value=done) as r:
            with self.assertRaises(core.HubError):
                self.hub.start_updater()
        self.assertEqual(r.call_args[0][0], ["launchctl", "kickstart", f"gui/{os.getuid()}/com.claude-hub.update"])


if __name__ == "__main__":
    unittest.main()
