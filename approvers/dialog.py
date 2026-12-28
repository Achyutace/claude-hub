#!/usr/bin/python3
"""系统弹窗审批。标准输入收 JSON；退出码 0 批准、1 驳回、2 超时、3 出错。"""
import json
import subprocess
import sys

LIMIT = 1200  # 对话框太长会把按钮挤出屏幕

# 内容只走 argv，脚本源码是常量，对方的原文无法注入
SCRIPT = """on run argv
set r to display dialog (item 1 of argv) with title "派活审批" buttons {"驳回", "批准"} default button "驳回" giving up after ((item 2 of argv) as integer)
if gave up of r then return "timeout"
return button returned of r
end run"""

CODES = {"批准": 0, "驳回": 1, "timeout": 2}


def main() -> int:
    try:
        r = json.load(sys.stdin)
        text = r["text"]
        if len(text) > LIMIT:
            text = f"{text[:LIMIT]}\n……（共 {len(r['text'])} 字，已截断）"
        msg = f"{r['from']} 派来一个任务\n文件夹：{r['folder']}\n模型：{r['model']}\n\n原文：\n{text}"
        p = subprocess.run(["osascript", "-e", SCRIPT, msg, str(int(r["timeout"]))], capture_output=True, text=True,
                           encoding="utf-8")
    except (ValueError, KeyError, TypeError, OSError) as e:
        print(f"弹窗审批：读请求或运行 osascript 失败（{e!r}）", file=sys.stderr)
        return 3
    out = p.stdout.strip()
    if p.returncode != 0 or out not in CODES:
        print(f"弹窗审批：osascript 退出码 {p.returncode}，输出 {out!r}，期望按钮名或超时；{p.stderr.strip()}", file=sys.stderr)
        return 3
    return CODES[out]


if __name__ == "__main__":
    sys.exit(main())
