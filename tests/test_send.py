"""派活的防重复：同一句话只派一次，上次没做成的可以再派。"""
import tempfile
import types
import unittest
from pathlib import Path

from hub import core, main


class MaySendTest(unittest.TestCase):
    def test_only_failed_can_go_again(self):
        store = core.Store(Path(tempfile.mkdtemp()) / "hub.db")
        hub = types.SimpleNamespace(store=store)
        ok = lambda to="bob": main.Hub._may_send(hub, "话1", to)
        self.assertTrue(ok())
        store.add_task("t1", "out", "bob", "做事", "sent")
        store.put("sent:话1:bob", "t1")
        for state in ("sent", "received", "waiting_approval", "running", "done", "rejected", "approval_timeout"):
            store.set_task("t1", state=state)
            self.assertFalse(ok(), state)
        store.set_task("t1", state="failed")
        self.assertTrue(ok())
        self.assertTrue(ok("amy"))
        # 重派之后又变回不许再派
        store.add_task("t2", "out", "bob", "做事", "sent")
        store.put("sent:话1:bob", "t2")
        self.assertFalse(ok())


if __name__ == "__main__":
    unittest.main()
