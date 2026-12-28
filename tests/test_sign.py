import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hub import core, sign


class SignTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        self.homes = {"小明 *": self.tmp / "a", "bob": self.tmp / "b"}
        self.roster = {"members": [
            {"name": n, "aliases": ["别名-" + n], "pubkey": sign.keygen(h), "inbox_topic": "t"}
            for n, h in self.homes.items()]}

    def signed(self, who="小明 *", as_=None):
        m = core.make_msg("task", as_ or who, "bob", {"text": "帮我跑一下 🚀\n第二行", "files": []})
        with mock.patch.object(core, "HOME", self.homes[who]):
            return sign.sign(m)

    def rejected(self, m, pattern):
        with self.assertRaisesRegex(core.HubError, pattern):
            sign.verify(m, self.roster)

    def test_roundtrip(self):
        m = core.make_msg("ack", "bob", "x", {"ref": "1"})
        with mock.patch.object(core, "HOME", self.homes["bob"]):
            s = sign.sign(m)
        self.assertNotIn("sig", m)
        sign.verify(s, self.roster)
        sign.verify(self.signed(), self.roster)  # 中文名、中文和 emoji 正文

    def test_tampered(self):
        s = self.signed()
        self.rejected({**s, "body": {"text": "改过", "files": []}}, "对不上")
        self.rejected({**s, "from": "bob"}, "对不上")
        self.rejected({**s, "id": "other"}, "对不上")

    def test_impersonation(self):
        self.rejected(self.signed("bob", as_="小明 *"), "对不上")

    def test_no_sig_unknown_and_alias(self):
        s = self.signed()
        self.rejected({k: v for k, v in s.items() if k != "sig"}, "没有签名")
        self.rejected({**s, "from": "路人"}, "名册里没有")
        self.rejected({**s, "from": "别名-小明 *"}, "名册里没有")

    def test_bad_pubkey(self):
        s = self.signed()
        good = self.roster["members"][0]["pubkey"]
        for bad in (good + "\nmember " + good, "ssh-rsa AAAA", ""):
            self.roster["members"][0]["pubkey"] = bad
            self.rejected(s, "公钥应是单行")

    def test_keygen(self):
        keys = self.homes["bob"] / "keys"
        self.assertEqual(stat.S_IMODE(keys.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((keys / "id_ed25519").stat().st_mode), 0o600)
        self.assertEqual(len(self.roster["members"][1]["pubkey"].split()), 2)
        with self.assertRaisesRegex(core.HubError, "已存在"):
            sign.keygen(self.homes["bob"])

    def test_sign_without_key(self):
        with mock.patch.object(core, "HOME", self.tmp / "none"):
            with self.assertRaisesRegex(core.HubError, "不存在"):
                sign.sign(core.make_msg("ack", "bob", "x", {"ref": "1"}))


if __name__ == "__main__":
    unittest.main()
