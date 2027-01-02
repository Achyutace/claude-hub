"""把一个文件夹下的 Claude 对话抽成纯文字，给干活会话看。

不直接放开 ~/.claude/projects：原始记录里有命令输出和文件内容，可能带密码；而且目录名会撞
（非字母数字一律变成横线，「甲乙」和「丙丁」是同一个目录），所以按每条记录里的 cwd 认，不按目录名认。
"""
import json
import os
import re
import time
from pathlib import Path

from . import access, core

CWD = re.compile(rb'"cwd":"((?:[^"\\]|\\.)*)"')
REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def _cwd(path: Path):
    with path.open("rb") as f:
        for line in f:
            m = CWD.search(line)
            if m:
                return json.loads(b'"' + m[1] + b'"')
    return None


def _read(path: Path) -> tuple:
    """(标题, [(时间, 谁, 文字)])。文件可能上百 MB，先按字节筛再解析。"""
    title, said, bad = "", [], 0
    with path.open("rb") as f:
        for line in f:
            if not any(k in line for k in (b'"type":"user"', b'"type":"assistant"', b'Title":"')):
                continue
            try:
                e = json.loads(line)
                title = e.get("customTitle") or e.get("aiTitle") or title
                if e.get("type") not in ("user", "assistant") or any(e.get(k) for k in ("isSidechain", "isMeta", "isCompactSummary")):
                    continue
                c = e["message"]["content"]
                text = c if isinstance(c, str) else "\n".join(b["text"] for b in c if b["type"] == "text")
                text = REMINDER.sub("", text).strip()
                if text:
                    said.append((e["timestamp"][:16], "主人" if e["type"] == "user" else "Claude", text))
            except (ValueError, KeyError, TypeError, AttributeError):
                if line.endswith(b"\n"):  # 没有换行符的末行是还在写入中
                    bad += 1
    if bad:
        core.log("talks", f"{path.name} 有 {bad} 行认不出来，已跳过")
    return title, said


def export(folder: str, dest: str) -> int:
    """抽到 dest 里，每个对话一个文件，返回个数。"""
    root = Path(os.environ.get("CLAUDE_HUB_TRANSCRIPTS", Path.home() / ".claude" / "projects"))
    os.makedirs(dest, mode=0o700)
    n = 0
    for path in root.glob("*/*.jsonl"):
        cwd = _cwd(path)
        if not cwd or not access.inside(cwd, folder):
            continue
        title, said = _read(path)
        if not said:
            continue
        day = time.strftime("%Y-%m-%d", time.localtime(path.stat().st_mtime))
        name = re.sub(r"[^\w-]+", "_", title)[:40].strip("_") or "无标题"
        body = "\n\n".join(f"## {who} {ts}（UTC）\n{text}" for ts, who, text in said)
        (Path(dest) / f"{day}_{name}_{path.stem[:8]}.md").write_text(f"# {title or '无标题'}\n\n{body}\n")
        n += 1
    return n
