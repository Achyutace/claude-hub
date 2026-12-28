"""本机的 Claude 接第三方模型（如 DeepSeek）：设置要带得到，密钥不能漏给别人派来的任务。用真的 claude 程序、假的模型服务。"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hub import access, core, run  # noqa: E402
from hub.resident import Resident  # noqa: E402
from tests.fake_anthropic import FakeAnthropic  # noqa: E402

KEY = "sk-fake-5f0c1d77e2"
CFG = {"claude_bin": shutil.which("claude"), "task_timeout_sec": 60, "worker_network_allow": [], "worker_extra_read": []}


@unittest.skipUnless(CFG["claude_bin"], "本机没有 claude")
class ThirdParty(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(access.canon(tempfile.mkdtemp(prefix="hub-third-")))
        self.home, self.work = self.tmp / "home", self.tmp / "work"
        for d in (self.home, self.work):
            d.mkdir()
        self.api = FakeAnthropic(
            f"env; echo; echo 我的进程树:; ps eww -o command= -p $PPID; ps -axeww; cat '{self.home}/claude_env.json'; echo 跑完了")
        (self.home / "claude_env.json").write_text(json.dumps({
            "ANTHROPIC_BASE_URL": self.api.url, "ANTHROPIC_AUTH_TOKEN": KEY, "ANTHROPIC_MODEL": "deepseek-flash[1m]",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "deepseek-flash[1m]", "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-flash"}))
        p = mock.patch.object(core, "HOME", self.home)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.clean)

    def clean(self):
        self.api.stop()
        shutil.rmtree(self.tmp)
        for d in (Path.home() / ".claude/projects").glob(f"*-{self.tmp.name}-*"):  # 名字里有本次独有的编号
            shutil.rmtree(d)

    def test_worker(self):
        r = run.work({"id": "t", "peer": "alice", "text": "看看环境"}, str(self.work), "rwx", "sonnet", CFG, lambda s: None)
        self.assertTrue(r["ok"], r)
        self.assertIn("我的进程树", r["text"], "命令没有真的运行")
        self.assertNotIn(KEY, r["text"], "密钥漏给了任务")
        self.assertIn((f"Bearer {KEY}", "deepseek-flash"), {(a, m.replace("[1m]", "")) for a, m in self.api.seen})

    def test_resident(self):
        r = Resident("admin", "sonnet", "测试", self.work, [str(self.work)], 10, claude_bin=CFG["claude_bin"])
        r.start()
        self.addCleanup(r.stop)
        self.assertEqual(r.ask("在吗", 60), "OK")


if __name__ == "__main__":
    unittest.main()
