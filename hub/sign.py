"""消息签名与验签，用系统的 ssh-keygen -Y。"""
import subprocess
import tempfile
from pathlib import Path

from hub import core

NAMESPACE = "claude-hub"
# allowed_signers 里的身份固定写死：成员名可能含中文、空格或通配符，不能拼进去
IDENTITY = "member"


def _keygen_run(step: str, args: list, data: bytes = b"") -> bytes:
    p = subprocess.run(["ssh-keygen", *args], input=data, capture_output=True)
    if p.returncode != 0:
        why = (p.stderr + p.stdout).decode(errors="replace").strip()
        raise core.HubError(f"{step}：ssh-keygen 退出码 {p.returncode}（{why}），期望 0")
    return p.stdout


def _public_key(line: str, what: str) -> str:
    """只留类型和公钥本体两段；多行或别的类型一律拒绝。"""
    parts = line.split()
    if len(line.strip().splitlines()) != 1 or len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise core.HubError(f"{what}：公钥应是单行的「ssh-ed25519 AAAA...」，实际是 {line!r}")
    return " ".join(parts[:2])


def keygen(home: Path) -> str:
    keys = Path(home) / "keys"
    key = keys / "id_ed25519"
    pub = keys / "id_ed25519.pub"
    for p in (key, pub):
        if p.exists():
            raise core.HubError(f"生成钥匙：{p} 已存在，不覆盖；期望这里还没有钥匙")
    Path(home).mkdir(mode=0o700, parents=True, exist_ok=True)
    keys.mkdir(mode=0o700, exist_ok=True)
    keys.chmod(0o700)
    _keygen_run("生成钥匙", ["-t", "ed25519", "-N", "", "-C", "claude-hub", "-f", str(key)])
    key.chmod(0o600)
    return _public_key(pub.read_text(), "生成钥匙")


def sign(m: dict) -> dict:
    core.check_msg(m)
    key = core.HOME / "keys" / "id_ed25519"
    if not key.is_file():
        raise core.HubError(f"签名：私钥 {key} 不存在，先运行安装命令")
    sig = _keygen_run("签名", ["-Y", "sign", "-f", str(key), "-n", NAMESPACE], core.signed_bytes(m))
    return {**m, "sig": sig.decode()}


def verify(m: dict, roster: dict) -> None:
    core.check_msg(m)
    sig = m.get("sig")
    if not isinstance(sig, str) or not sig:
        raise core.HubError(f"验签：消息 {m['id']} 没有签名（sig），期望是签过名的消息")
    who = next((x for x in roster["members"] if x["name"] == m["from"]), None)
    if who is None:
        raise core.HubError(f"验签：名册里没有发送人「{m['from']}」，现有 {[x['name'] for x in roster['members']]}")
    pub = _public_key(who["pubkey"], f"验签：名册里「{who['name']}」")
    with tempfile.TemporaryDirectory() as d:
        signers = Path(d) / "allowed_signers"
        sigfile = Path(d) / "sig"
        signers.write_text(f"{IDENTITY} {pub}\n")
        sigfile.write_text(sig)
        _keygen_run(f"验签：消息 {m['id']} 与「{who['name']}」的公钥对不上",
                    ["-Y", "verify", "-f", str(signers), "-I", IDENTITY, "-n", NAMESPACE, "-s", str(sigfile)],
                    core.signed_bytes(m))
