"""名册同步：在一台登记或移出，大家自动跟上。纯逻辑加一个写文件，收发在 main.py。

规则：成员取并集，移出的取并集，移出压过登记。这样不需要版本号，谁先谁后、离线多久都能对齐。
先后顺序（就是接任顺序）由每个人的加入时间算出来，不能各排各的：顺序不同，两台会都以为该自己当 super admin。
已有成员的名字和公钥绝不因为同步而改变，否则一条消息就能冒名顶替。
"""
import hashlib
import json
import os
import re
import tempfile

from . import core, sign
from .core import HubError

KEYS = ("name", "aliases", "pubkey", "inbox_topic", "since")
NAME = re.compile(r"[a-z0-9-]{1,20}")
ALIAS = re.compile(r"[^\s{}]{1,30}")


def _key(e: dict) -> str:
    return sign._public_key(e["pubkey"], f"名册里「{e['name']}」")


def settle(roster: dict) -> dict:
    """排好顺序、去掉撞了的别名。旧名册没有加入时间，按原来的位置当作 1、2、3……"""
    members = [{**m, "since": m.get("since", i)} for i, m in enumerate(roster["members"], 1)]
    members.sort(key=lambda m: (m["since"], m["name"]))
    words = {m["name"] for m in members}
    for m in members:
        m["aliases"] = [a for a in m["aliases"] if a not in words]
        words.update(m["aliases"])
    return {**roster, "members": members, "removed": roster.get("removed", [])}


def fingerprint(roster: dict) -> str:
    """两边相同就不用同步。随心跳发出。"""
    r = settle(roster)
    data = [[[m["name"], sorted(m["aliases"]), _key(m), m["since"]] for m in r["members"]], sorted(x["pubkey"] for x in r["removed"])]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()[:16]


def check(body: dict) -> dict:
    """别人发来的名册：只留认识的字段，有一处不合规就整份不要。"""
    try:
        members = [{k: m[k] for k in KEYS} for m in body["members"]]
        removed = [{"name": r["name"], "pubkey": r["pubkey"]} for r in body["removed"]]
        for e in members + removed:
            if not isinstance(e["name"], str) or not NAME.fullmatch(e["name"]):
                raise HubError(f"核对名册：名字 {e['name']!r} 不合规")
            e["pubkey"] = _key(e)
        for m in members:
            if m["inbox_topic"] != f"hub-in-{m['name']}":
                raise HubError(f"核对名册：{m['name']} 的收件频道不对")
            if isinstance(m["since"], bool) or not isinstance(m["since"], (int, float)) or not 0 < m["since"] < 1e11:
                raise HubError(f"核对名册：{m['name']} 的加入时间不合规")
            if not isinstance(m["aliases"], list) or not all(isinstance(a, str) and ALIAS.fullmatch(a) for a in m["aliases"]):
                raise HubError(f"核对名册：{m['name']} 的别名不合规")
    except (KeyError, TypeError, AttributeError) as e:
        raise HubError(f"核对名册：格式不对（{type(e).__name__}: {e}）")
    return {"members": members, "removed": removed}


def merge(mine: dict, theirs: dict, me: str) -> tuple:
    """返回 (新名册, 要告诉主人的冲突)。theirs 须先过 check。谁并谁、先并后并，结果都一样。"""
    notes = []
    mine = settle(mine)
    my_key = _key(core.member(mine, me))
    removed = {r["pubkey"]: r for r in mine["removed"]}
    for r in theirs["removed"]:
        if r["pubkey"] == my_key:
            notes.append("有人把这台电脑移出了名册，别的成员不会再收你的消息")
        else:
            removed.setdefault(r["pubkey"], r)
    out = {_key(m): m for m in mine["members"] if _key(m) not in removed}
    taken = {m["name"]: k for k, m in out.items()}
    for m in theirs["members"]:
        k = m["pubkey"]
        if k in removed:
            continue
        if taken.get(m["name"], k) != k or (k in out and out[k]["name"] != m["name"]):
            notes.append(f"{m['name']} 的名字或公钥和这里登记的不一样，没有改动")
            continue
        old = out.get(k, m)
        out[k] = {**old, "since": min(old["since"], m["since"]), "aliases": sorted({*old["aliases"], *m["aliases"]})}
        taken[m["name"]] = k
    return settle({**mine, "members": list(out.values()), "removed": sorted(removed.values(), key=lambda r: r["pubkey"])}), notes


def save(roster: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(core.HOME), prefix=".roster-")  # 只有自己能读
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(roster, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, str(core.HOME / "roster.json"))
