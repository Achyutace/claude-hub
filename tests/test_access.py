"""开放文件夹与权限判断。主目录、数据目录都指到临时目录。"""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hub import access, core
from hub.core import HubError


class AccessTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(access.canon(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.root)
        self.home, self.data = self.root / "home", self.root / "home/数据"
        for d in ("数据", "work/甲/子", "work/乙", "Library/x", ".ssh", ".claude/projects"):
            (self.home / d).mkdir(parents=True)
        for p in (mock.patch.dict(os.environ, HOME=str(self.home)), mock.patch.object(core, "HOME", self.data),
                  mock.patch.object(core, "log")):
            p.start()
            self.addCleanup(p.stop)
        self.a = self.home / "work/甲"

    def test_open_decide_close(self):
        self.assertEqual(access.folders(), [])
        self.assertEqual(access.decide("bob", str(self.a)), "deny")
        access.open_folder(self.a)
        self.assertEqual(access.folders(), [{"path": str(self.a), "rwx": "rwx", "auto": []}])
        self.assertEqual(access.decide("bob", str(self.a / "子")), "ask")
        self.assertEqual(access.decide("bob", str(self.home / "work/乙")), "deny")
        self.assertEqual(access.decide("bob", str(self.home / "work")), "deny")
        access.set_auto(self.a, "bob", True)
        self.assertEqual(access.decide("bob", str(self.a)), "auto")
        self.assertEqual(access.decide("别人", str(self.a)), "ask")
        access.open_folder("~/work/甲", "r")  # 再开一次 = 改权限，免审批名单保留
        self.assertEqual(access.folders(), [{"path": str(self.a), "rwx": "r", "auto": ["bob"]}])
        access.set_auto(self.a, "bob", False)
        self.assertEqual(access.decide("bob", str(self.a)), "ask")
        access.close_folder(self.a)
        self.assertEqual(access.folders(), [])
        self.assertEqual((self.data / "folders.json").stat().st_mode & 0o777, 0o600)

    def test_forbidden(self):
        (self.home / "work/link").symlink_to(self.home / ".ssh")
        bad = ["/", "~", "~/Library", "~/Library/x", "~/.ssh", "~/.claude", "~/.claude/projects", self.data, self.root,
               "~/work/link", "~/work/../.ssh", "/usr", "/opt", "/System/Volumes/Data"]
        if os.path.isdir(str(self.home).upper()):  # 磁盘不分大小写时，换个大小写也不能绕过去
            bad += [str(self.home / "LIBRARY"), str(self.home / ".SSH")]
        for p in bad:
            with self.subTest(p=p), self.assertRaises(HubError):
                access.open_folder(p)
        self.assertEqual(access.folders(), [])

    def test_bad_input(self):
        (self.home / "work/a(1)").mkdir()
        for args in ((self.home / "work/没有",), (self.a, "x"), (self.a, "rx"), (self.home / "work/a(1)",)):
            with self.subTest(args=args), self.assertRaises(HubError):
                access.open_folder(*args)
        for fn in (lambda: access.close_folder(self.a), lambda: access.set_auto(self.a, "bob", True)):
            self.assertRaises(HubError, fn)

    def test_no_nesting(self):
        access.open_folder(self.a)
        for p in (self.a / "子", self.home / "work"):
            with self.assertRaisesRegex(HubError, "互相包含"):
                access.open_folder(p)

    def test_symlink_is_resolved(self):
        (self.home / "work/link").symlink_to(self.a)
        access.open_folder(self.home / "work/link")
        self.assertEqual(access.folders()[0]["path"], str(self.a))

    def test_swapped_for_symlink_after_open(self):
        access.open_folder(self.a)
        shutil.rmtree(self.a)
        self.a.symlink_to(self.home / ".ssh")
        self.assertEqual(access.decide("bob", str(self.a)), "deny")
        self.a.unlink()
        access.close_folder(self.a)  # 文件夹没了也关得掉
        self.assertEqual(access.folders(), [])

    def test_hand_edited_list(self):
        f = self.data / "folders.json"
        f.write_text(json.dumps({"folders": [{"path": str(self.home), "rwx": "rwx", "auto": ["bob"]}]}))
        self.assertEqual(access.decide("bob", str(self.home / ".ssh")), "deny")
        f.write_text("{坏的")
        self.assertRaises(HubError, access.folders)


if __name__ == "__main__":
    unittest.main()
