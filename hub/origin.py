"""从 Claude Code 会话记录里取人亲口说过的话。"""
import json
import os
import re
from datetime import datetime
from pathlib import Path

from hub import core

SESSION_ID = re.compile(r"[0-9A-Za-z-]{8,64}")
MIN_PREFIX = 8
# 任何一个为真，这一行就不算人说的
NOT_TYPED = ("isSidechain", "isMeta", "isCompactSummary", "hostSaysNotTyped")


def _transcripts(session_id: str) -> list:
    if not SESSION_ID.fullmatch(session_id):
        raise core.HubError(f"读会话记录：会话编号 {session_id!r} 不合法，期望 8 到 64 位字母、数字或连字符")
    root = Path(os.environ.get("CLAUDE_HUB_TRANSCRIPTS", Path.home() / ".claude" / "projects"))
    files = sorted(root.glob(f"*/{session_id}.jsonl"))
    if not files:
        raise core.HubError(f"读会话记录：{root} 下没有找到 {session_id}.jsonl")
    return files


def _human_text(entry: dict):
    """这一行是人说的话就返回原文，否则返回 None。"""
    origin = entry.get("origin")
    if entry.get("type") != "user" or not isinstance(origin, dict) or origin.get("kind") != "human":
        return None
    if any(entry.get(k) for k in NOT_TYPED):
        return None
    content = entry["message"]["content"]
    if isinstance(content, str):
        return content or None
    if any(b["type"] == "tool_result" for b in content):
        return None
    return "\n".join(b["text"] for b in content if b["type"] == "text") or None


def _all(session_id: str) -> list:
    """全部人话，新的在前，同一编号只算一次。"""
    found = {}
    for path in _transcripts(session_id):
        bad = 0
        with path.open("rb") as f:
            for line in f:  # 文件可能上百 MB，逐行读
                if b'"human"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                    text = _human_text(entry)
                    if text is None:
                        continue
                    ts = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")).timestamp()
                    found.setdefault(entry["uuid"], {"id": entry["uuid"], "ts": ts, "text": text})
                except (ValueError, KeyError, TypeError, AttributeError):
                    # 没有换行符的末行是还在写入中，忽略；其余才算坏行
                    if line.endswith(b"\n"):
                        bad += 1
        if bad:
            core.log("origin", f"读会话记录：{path} 有 {bad} 行损坏或格式不认识，已跳过")
    return sorted(reversed(list(found.values())), key=lambda x: x["ts"], reverse=True)


def said(session_id: str, limit: int = 10) -> list:
    return _all(session_id)[:limit]


def pick(session_id: str, ids: "list[str] | None") -> list:
    items = _all(session_id)
    if not ids:
        if not items:
            raise core.HubError(f"取人话：会话 {session_id} 里没有人说过的话")
        return items[:1]
    picked = {}
    for i in ids:
        if len(i) < MIN_PREFIX:
            raise core.HubError(f"取人话：编号「{i}」太短，至少给前 {MIN_PREFIX} 位")
        hits = [x for x in items if x["id"].startswith(i)]
        if not hits:
            raise core.HubError(f"取人话：编号「{i}」找不到。这句不是人说的，或不在这个会话里")
        if len(hits) > 1:
            raise core.HubError(f"取人话：编号「{i}」匹配到 {len(hits)} 条，请给更长的编号")
        picked[hits[0]["id"]] = hits[0]
    return list(picked.values())
