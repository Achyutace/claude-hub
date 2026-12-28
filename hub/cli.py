"""命令行 hub：改开放文件夹，或把请求写进台账等后台程序回话。"""
import argparse
import json
import os
import sys
import time
import uuid

from . import core
from .core import HubError

ALIVE_STALE = 10       # 后台每 2 秒写一次 alive
REPLY_TIMEOUT = 600
REPLY_POLL = 0.3
WAIT_POLL = 1
WAIT_GRACE = 60        # wait 要扛得住后台重启

STATES = {
    "received": "已收到", "planning": "在安排", "waiting_approval": "等批准", "running": "进行中",
    "done": "完成", "failed": "失败", "rejected": "被驳回", "approval_timeout": "审批超时",
    "sent": "已发出", "acked": "对方已收到",
}
FINISHED = ("done", "failed", "rejected", "approval_timeout")


def alive(store, limit=None) -> bool:
    t = store.get("alive")
    return t is not None and time.time() - t <= (ALIVE_STALE if limit is None else limit)


def first_line(text: str, n: int) -> str:
    return (text.splitlines() or [""])[0][:n]


def session_id() -> str:
    s = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not s:
        raise HubError("取会话编号：环境变量 CLAUDE_CODE_SESSION_ID 没有设置，要在 Claude Code 会话里运行")
    return s


def request(store, op: str, args: dict) -> int:
    if not alive(store):
        raise HubError("发请求：后台程序没在运行，请求没有写入")
    rid = str(uuid.uuid4())
    store.run("INSERT INTO requests(id,op,args,created) VALUES(?,?,?,?)",
              (rid, op, json.dumps(args, ensure_ascii=False), time.time()))
    deadline = time.time() + REPLY_TIMEOUT
    while True:
        raw = store.one("SELECT reply FROM requests WHERE id=?", (rid,))
        if raw is None:
            raise HubError("等回复：请求记录不见了，请用 hub tasks 核对")
        raw = raw["reply"]
        if raw is not None:
            break
        why = None
        if not alive(store):
            why = "后台程序中途停了"
        elif time.time() > deadline:
            why = f"超过 {REPLY_TIMEOUT} 秒没有回复"
        # 删不到说明回复刚好到了，下一轮照常处理
        if why and store.run("DELETE FROM requests WHERE id=? AND reply IS NULL", (rid,)):
            raise HubError(f"等回复：{why}。后台可能已经取走请求，请用 hub tasks 核对")
        time.sleep(REPLY_POLL)
    store.run("DELETE FROM requests WHERE id=?", (rid,))
    try:
        reply = json.loads(raw)
        code, text = reply["code"], reply["text"]
    except (ValueError, KeyError, TypeError):
        raise HubError(f"读回复：格式不对，期望含 code 和 text 的 JSON，实际是 {raw[:200]}")
    if type(code) is not int:
        raise HubError(f"读回复：code 应为整数，实际是 {code!r}（{text}）")
    print(text)
    return code


def cmd_send(a) -> int:
    sid = session_id()
    files = [os.path.abspath(f) for f in a.file]
    for f in files:
        if not os.path.isfile(f):
            raise HubError(f"检查附件：{f} 不存在或不是普通文件")
    return request(core.Store(), "send", {"session_id": sid, "to": a.to, "msg_ids": a.msg,
                                          "files": files, "sure": a.sure})


def cmd_again(a) -> int:
    if len(a.id) < 4:
        raise HubError("找任务：编号至少要给 4 位")
    store = core.Store()
    sql = "SELECT id,peer,text FROM tasks WHERE dir='in'"
    found = store.rows(sql + " AND substr(id,1,?)=? ORDER BY created DESC", (len(a.id), a.id))
    if len(found) != 1:
        cand = found or store.rows(sql + " ORDER BY created DESC LIMIT 10")
        lines = "".join(f"\n  {t['id'][:13]} {t['peer']} {first_line(t['text'], 40)}" for t in cand)
        what = "对应多个任务" if found else "没有对应的收到任务"
        raise HubError(f"找任务：{a.id} {what}。候选：{lines or '无'}")
    return request(store, "again", {"id": found[0]["id"]})


def cmd_said(a) -> int:
    sid = session_id()
    from . import origin
    for s in origin.said(sid, a.limit):
        ts = s["ts"]
        if not isinstance(ts, str):
            ts = time.strftime("%m-%d %H:%M", time.localtime(ts))
        print(f"{s['id'][:8]}  {ts}  {first_line(s['text'], 60)}")
    return 0


def cmd_status(a) -> int:
    store = core.Store()
    up = alive(store)
    print("后台程序：" + ("在运行" if up else "没在运行"))
    print(f"本机：{core.load_config()['me']}")
    marks = ",".join("?" * len(FINISHED))
    groups = store.rows(f"SELECT state,COUNT(*) c FROM tasks WHERE state NOT IN ({marks}) GROUP BY state", FINISHED)
    detail = "，".join(f"{STATES.get(g['state'], g['state'])} {g['c']}" for g in groups)
    print(f"进行中的任务：{sum(g['c'] for g in groups)}" + (f"（{detail}）" if detail else ""))
    n = store.one("SELECT COUNT(*) c FROM msgs WHERE dir='out' AND acked=0 AND type NOT IN ('ack','beat')")["c"]
    print(f"没收到回执的消息：{n}")
    print(f"没说的新话：{store.one('SELECT COUNT(*) c FROM news WHERE told=0')['c']}")
    extra = store.get("status")
    if extra is not None:
        print(extra if isinstance(extra, str) else "\n".join(extra))
    return 0 if up else 1


def cmd_tasks(a) -> int:
    rows = core.Store().rows("SELECT * FROM tasks ORDER BY created DESC LIMIT ?", (a.limit,))
    if not rows:
        print("还没有任务。")
    for t in rows:
        way = "收到" if t["dir"] == "in" else "发出"
        print(f"{t['id'][:8]}  {way}  {t['peer']}  {STATES.get(t['state'], t['state'])}  {first_line(t['text'], 40)}")
        if t["result"]:
            print(f"    {first_line(t['result'], 60)}")
    return 0


def cmd_folders(a) -> int:
    from . import access
    if a.action == "open":
        access.open_folder(a.path, a.rwx)
        from doctor import protected_folders  # 装好后和 hub 包在同一个目录
        warn = protected_folders()
        if warn:
            print(f"还差一步，要用户自己做：{warn}\n")
    elif a.action == "close":
        access.close_folder(a.path)
    elif a.action == "auto":
        who = core.member(core.load_roster(), a.name)["name"]
        access.set_auto(a.path, who, a.switch == "on")
    opened = access.folders()
    if not opened:
        print("现在没有对外开放任何文件夹")
    for f in opened:
        print(f"{f['path']}  {f['rwx']}  免审批：{'、'.join(f['auto']) or '无'}")
    return 0


def cmd_wait(a) -> int:
    store = core.Store()
    if not alive(store):
        raise HubError("等新话：后台程序没在运行")
    while True:
        # 逐行认领，两个 wait 同时跑也不会重复说
        mine = [r for r in store.rows("SELECT id,text FROM news WHERE told=0 ORDER BY id")
                if store.run("UPDATE news SET told=1 WHERE id=? AND told=0", (r["id"],)) == 1]
        if mine:
            break
        if not alive(store, WAIT_GRACE):
            raise HubError(f"等新话：后台程序停了超过 {WAIT_GRACE} 秒")
        time.sleep(WAIT_POLL)
    try:
        sys.stdout.write("".join(r["text"] + "\n" for r in mine) + "（说完后请重新在后台运行 hub wait）\n")
        sys.stdout.flush()
    except OSError as e:
        for r in mine:
            store.run("UPDATE news SET told=0 WHERE id=?", (r["id"],))
        raise HubError(f"打印新话：输出失败（{e}），这些话留到下次再说")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hub")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, to=sub):
        q = to.add_parser(name)
        q.set_defaults(fn=fn)
        return q

    q = add("send", cmd_send)
    q.add_argument("--to", required=True)
    q.add_argument("--msg", action="extend", nargs="+", default=[])
    q.add_argument("--file", action="extend", nargs="+", default=[])
    q.add_argument("--sure", action="store_true")
    add("again", cmd_again).add_argument("id")
    add("said", cmd_said).add_argument("--limit", type=int, default=10)
    add("status", cmd_status)
    add("tasks", cmd_tasks).add_argument("--limit", type=int, default=20)
    add("wait", cmd_wait)

    q = add("folders", cmd_folders)
    q.set_defaults(action=None)
    acts = q.add_subparsers(dest="action")
    o = acts.add_parser("open")
    o.add_argument("path")
    o.add_argument("--rwx", default="rwx")
    acts.add_parser("close").add_argument("path")
    u = acts.add_parser("auto")
    u.add_argument("path")
    u.add_argument("name")
    u.add_argument("switch", choices=["on", "off"])
    return p


def main(argv=None) -> int:
    a = parser().parse_args(argv)
    try:
        return a.fn(a)
    except HubError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
