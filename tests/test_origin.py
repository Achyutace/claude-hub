import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hub import core, origin

SID = "11111111-2222-3333-4444-555555555555"


def line(uid, content, second=0, kind="human", **extra):
    e = {"type": "user", "uuid": uid, "timestamp": f"2026-12-26T07:22:{second:02d}.123Z",
         "message": {"role": "user", "content": content}, **extra}
    if kind:
        e["origin"] = {"kind": kind}
    return json.dumps(e, ensure_ascii=False) + "\n"


class OriginTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        p = mock.patch.dict(os.environ, {"CLAUDE_HUB_TRANSCRIPTS": d.name})
        p.start()
        self.addCleanup(p.stop)

    def write(self, *lines, project="p"):
        f = self.root / project / f"{SID}.jsonl"
        f.parent.mkdir(exist_ok=True)
        f.write_text("".join(lines), encoding="utf-8")

    def ids(self, items):
        return [x["id"] for x in items]

    def test_only_human(self):
        self.write(
            line("string00", "  原话 🚀 \n", 1),
            line("blocks00", [{"type": "text", "text": "甲 "}, {"type": "image"}, {"type": "text", "text": "乙"}], 2),
            line("peer0000", "x", 3, kind="peer"),
            line("notify00", "x", 3, kind="task-notification"),
            line("printp00", "human", 3, kind=None),
            line("side0000", "x", 3, isSidechain=True),
            line("meta0000", "x", 3, isMeta=True),
            line("compact0", "x", 3, isCompactSummary=True),
            line("nottyped", "x", 3, hostSaysNotTyped=True),
            line("tool0000", [{"type": "text", "text": "x"}, {"type": "tool_result", "content": "y"}], 3),
            line("image000", [{"type": "image"}], 3),
            line("assist00", "x", 3).replace('"type": "user"', '"type": "assistant"'),
        )
        got = origin.said(SID)
        self.assertEqual([(x["id"], x["text"]) for x in got], [("blocks00", "甲 \n乙"), ("string00", "  原话 🚀 \n")])
        self.assertAlmostEqual(got[1]["ts"], 1798269721.123, places=3)
        with self.assertRaisesRegex(core.HubError, "不是人说的"):
            origin.pick(SID, ["peer0000"])

    def test_broken_lines(self):
        self.write(line("first000", "a", 1), '{"origin":{"kind":"human"\n', line("second00", "b", 2),
                   line("partial0", "c", 3)[:-20])
        with mock.patch.object(core, "log") as log:
            self.assertEqual(self.ids(origin.said(SID)), ["second00", "first000"])
        self.assertIn("有 1 行", log.call_args[0][1])

    def test_order_limit_and_multiple_files(self):
        lines = [line(f"msg{n:05d}", str(n), n) for n in range(15)]
        self.write(*lines[::2])
        self.write(*lines[1::2], lines[0], project="q")
        self.assertEqual(self.ids(origin.said(SID)), [f"msg{n:05d}" for n in range(14, 4, -1)])
        self.assertEqual(len(origin.said(SID, limit=100)), 15)
        self.assertEqual(self.ids(origin.pick(SID, None)), ["msg00014"])
        self.assertEqual(self.ids(origin.pick(SID, [])), ["msg00014"])
        # 超出 limit 的旧话也能指认；顺序按给的，重复只取一次
        self.assertEqual(self.ids(origin.pick(SID, ["msg00000", "msg00012", "msg00000"])), ["msg00000", "msg00012"])

    def test_prefix(self):
        self.write(line("abcdefgh-1", "a", 1), line("abcdefgh-2", "b", 2), line("zzzzzzzz-3", "c", 3))
        self.assertEqual(self.ids(origin.pick(SID, ["zzzzzzzz"])), ["zzzzzzzz-3"])
        for bad, why in (("zzzzzzz", "太短"), ("abcdefgh", "匹配到 2 条"), ("qqqqqqqq", "不在这个会话里")):
            with self.assertRaisesRegex(core.HubError, why):
                origin.pick(SID, [bad])

    def test_bad_session(self):
        for bad in ("../../etc/passwd", "*" * 8, "short", SID + "\n"):
            with self.assertRaisesRegex(core.HubError, "不合法"):
                origin.said(bad)
        with self.assertRaisesRegex(core.HubError, "没有找到"):
            origin.said(SID)

    def test_nothing_said(self):
        self.write(line("peer0000", "x", kind="peer"))
        self.assertEqual(origin.said(SID), [])
        with self.assertRaisesRegex(core.HubError, "没有人说过"):
            origin.pick(SID, None)


if __name__ == "__main__":
    unittest.main()
