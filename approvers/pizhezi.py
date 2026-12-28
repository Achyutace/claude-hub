#!/usr/bin/python3
"""手机批折子审批：包一层 ask_owner.py。退出码 0 批准、1 驳回、2 超时、3 出错。"""
import argparse
import json
import os
import subprocess
import sys

# 整张奏折是一条 ntfy 消息，上限 4096 字节，给其余字段和 JSON 转义留余量
ACTION_CHARS = 60
DETAIL_BYTES = 2400


def size(s: str) -> int:
    """放进 JSON 之后占的字节数：引号、换行转义后会变长。"""
    return len(json.dumps(s, ensure_ascii=False).encode())


def clip(s: str) -> str:
    if size(s) <= DETAIL_BYTES:
        return s
    head, mark = s[:DETAIL_BYTES], f"……（共 {len(s)} 字，已截断）"
    while size(head + mark) > DETAIL_BYTES:
        head = head[:-20]
    return head + mark


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--script", default=os.environ.get("PIZHEZI_ASK_OWNER"))
    script = ap.parse_args().script
    if not script:
        print("批折子审批：没给 ask_owner.py 的路径，期望 --script 或环境变量 PIZHEZI_ASK_OWNER", file=sys.stderr)
        return 3
    try:
        r = json.load(sys.stdin)
        action = f"批准 {r['from']} 派的任务（{r['model']}）"[:ACTION_CHARS]
        detail = clip(f"文件夹：{r['folder']}　模型：{r['model']}　原文：{r['text']}")
        p = subprocess.run([sys.executable, script, "request", "--from", str(r["from"]), "--action", action,
                            "--detail", detail, "--ttl", str(int(r["timeout"]))],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except (ValueError, KeyError, TypeError, OSError) as e:
        print(f"批折子审批：读请求或运行 {script} 失败（{e!r}）", file=sys.stderr)
        return 3
    if p.returncode == 0:
        return 0
    err = p.stderr.decode(errors="replace").strip()
    last = err.splitlines()[-1] if err else ""
    # 驳回和超时的退出码都是 1，只能看最后一行
    if p.returncode == 1 and last.startswith("驳回"):
        return 1
    if p.returncode == 1 and last.startswith("超时"):
        return 2
    print(f"批折子审批：{script} 退出码 {p.returncode}，期望批准、驳回或超时；{err}", file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
