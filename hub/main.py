"""后台程序：每台电脑一个。把收发、admin、审批、干活、接替串起来。

主循环只记账和分派，慢的事（admin 判断、审批、干活、传文件）都在各自线程里，不挡心跳。
"""
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from . import access, files, gate, origin, run
from . import roster as rosters
from .admin import Admin, load_prompt
from .bus import Bus
from .core import HOME, HubError, Store, load_config, load_roster, log, make_msg, member
from .lease import Lease
from .super import Super

STATE_WORDS = {"waiting_approval": "正在等对方批准", "running": "开始做了", "rejected": "被对方驳回了",
               "approval_timeout": "对方一直没有批，先搁着了"}
UPDATER = "com.claude-hub.update"  # installer.py 装的定时任务
LAG_SEC = 86400                    # 落后这么久还没跟上，才告诉主人


def my_version():
    """安装时记下的 [提交时间, 提交编号]；不是用 git 装的没有。"""
    f = Path(__file__).resolve().parent.parent / "VERSION"
    return json.loads(f.read_text()) if f.is_file() else None


class Hub:
    def __init__(self):
        self.cfg, self.roster, self.store = load_config(), rosters.settle(load_roster()), Store()
        self.me = member(self.roster, self.cfg["me"])["name"]
        self.bus = Bus(self.cfg, self.roster, self.store, self.on_msg)
        self.admin = Admin(self.cfg, self.roster, self.store)
        self.super = Super(self.cfg, self.roster, self.store)
        self.lease = Lease(self.me, [m["name"] for m in self.roster["members"]], self.cfg["heartbeat_sec"],
                           self.cfg["stepdown_sec"], self.cfg["takeover_sec"], time.time)
        self.lease_lock = threading.Lock()
        self.super_starting = False
        self.roster_lock, self.synced = threading.Lock(), {}  # 对方名字 → 上次发名册时双方的指纹
        self.version = my_version()
        self.beats, self.known_offline = {}, set()
        self.folder_locks, self.folder_guard = {}, threading.Lock()
        self.halt = threading.Event()

    # ---------- 小工具 ----------
    def bg(self, what: str, fn, *args) -> None:
        """后台跑一件事；出错记日志、进流水、告诉主人，不让它悄悄消失。"""
        def body():
            try:
                fn(*args)
            except Exception as e:  # 线程边界：任何异常都要让人看见
                log("hub", f"{what}失败：{e}\n{traceback.format_exc()}")
                self.store.event("error", f"{what}失败：{e}")
                self.store.tell(f"出错了：{what}失败，{e}")
        threading.Thread(target=body, name=what, daemon=True).start()

    def post(self, type_: str, to: str, body: dict) -> dict:
        m = make_msg(type_, self.me, to, body)
        self.bus.send(m)
        return m

    def status(self, task: dict, state: str, text: str = "") -> None:
        self.store.set_task(task["id"], state=state)
        self.store.event("task", f"{task['peer']} 的任务 {task['id'][:8]} → {state} {text}".strip())
        self.post("status", task["peer"], {"ref": task["id"], "state": state, "text": text})

    # ---------- 收 ----------
    def on_msg(self, m: dict) -> None:
        t, b, peer = m["type"], m["body"], m["from"]
        if t == "beat":
            with self.lease_lock:
                self.lease.seen(peer, b["is_super"], b["super_ok"])
                boss = self.lease.current()
            self.beats[peer] = {"ts": time.time(), **b}
            if peer != self.me:
                # 名册由 super admin 汇总分发：只和它对。还不认识它的新人，先和自称是的、或随便谁对上
                if boss in (self.me, peer, None) or b["is_super"]:
                    self.offer_roster(peer, b.get("roster"))
                if boss in (self.me, peer):
                    self.follow_version(peer, b.get("ver"), boss == self.me)
            return
        if t == "ack":
            self.store.run("UPDATE tasks SET state='acked' WHERE id=? AND dir='out' AND state='sent'", (b["ref"],))
            return
        self.store.event("recv", f"{peer} → 我 {t} {str(b.get('text', ''))[:200]}")
        if t == "task":
            if self.store.add_task(m["id"], "in", peer, b["text"], "received"):
                self.store.put(f"files:{m['id']}", b["files"])
        elif t in ("status", "result"):
            task = self.store.one("SELECT * FROM tasks WHERE id=? AND dir='out' AND peer=?", (b["ref"], peer))
            if not task:
                self.store.event("warn", f"{peer} 回了一个我没派过的任务 {b['ref']}，已忽略")
            elif t == "status":
                self.store.set_task(b["ref"], state=b["state"])
                if b["state"] in ("rejected", "approval_timeout"):
                    self.store.tell(f"你派给 {peer} 的「{task['text'][:30]}」{STATE_WORDS[b['state']]}。{b['text']}")
            else:
                self.store.set_task(b["ref"], state="done" if b["ok"] else "failed", result=b["text"])
                self.bg("取回结果文件", self.take_result, peer, task, b)
        elif t == "roster":
            self.take_roster(peer, b)
        elif t == "escalate":
            self.bg("处理上报", self.judge, peer, b)
        elif t == "verdict":
            self.store.tell(f"super admin（{peer}）说：{b['text']}")

    # ---------- 名册 ----------
    def offer_roster(self, peer: str, theirs) -> None:
        """心跳里的指纹和我的不一样，就把我的名册发给他。旧版程序没有指纹，也不认这种消息，不发。"""
        if not theirs:
            return
        with self.roster_lock:
            pair = (theirs, rosters.fingerprint(self.roster))
            if pair[0] == pair[1] or self.synced.get(peer) == pair:
                return
            self.synced[peer] = pair
            body = {"members": self.roster["members"], "removed": self.roster["removed"]}
        self.post("roster", peer, body)

    def take_roster(self, peer: str, b: dict) -> None:
        theirs = rosters.check(b)
        with self.roster_lock:
            new, notes = rosters.merge(self.roster, theirs, self.me)
            old = {m["name"] for m in self.roster["members"]}
            now = {m["name"] for m in new["members"]}
            if rosters.fingerprint(new) != rosters.fingerprint(self.roster):
                rosters.save(new)
                # 收发、admin、super 共用这一个字典，就地换掉里面的内容
                self.roster["removed"] = new["removed"]
                self.roster["members"] = new["members"]
                with self.lease_lock:
                    self.lease.set_order([m["name"] for m in new["members"]])
                for who, name in ((self.admin, "admin"), (self.super, "super")):
                    who.resident.set_prompt(load_prompt(name, self.cfg, self.roster))
        for n in sorted(old - now):
            self.store.run("UPDATE msgs SET acked=1 WHERE dir='out' AND peer=? AND acked=0", (n,))  # 没人收了，别再重发
            self.beats.pop(n, None)
            self.known_offline.discard(n)
        if now != old:
            words = [f"{w}{'、'.join(sorted(s))}" for w, s in (("新加入 ", now - old), ("移出 ", old - now)) if s]
            self.store.event("roster", f"{peer} 同步来名册：{'；'.join(words)}")
            self.store.tell(f"名册已自动更新（从 {peer} 同步）：{'；'.join(words)}。")
        for n in notes:
            self.store.event("roster", f"{peer} 同步来名册：{n}")
            if self.store.get(f"roster.told.{n}") is None:
                self.store.put(f"roster.told.{n}", True)
                self.store.tell(f"同步名册时发现：{n}（来自 {peer}）。")

    # ---------- 版本 ----------
    def follow_version(self, peer: str, theirs, i_am_super: bool) -> None:
        """跟着 super admin 的版本走；super 自己见到更新的也去更新，并盯着谁一直没跟上。"""
        if not self.version:
            return
        if theirs and theirs[0] > self.version[0]:
            if self.store.get("update.kicked") != theirs[1]:  # 同一版只试一次，装不上也不会反复重启
                self.store.put("update.kicked", theirs[1])
                self.bg("自动更新", self.start_updater)
        if not i_am_super:
            return
        key, lag = f"update.lag.{peer}", bool(not theirs or theirs[0] < self.version[0])
        seen = self.store.get(key)
        if not lag:
            if seen:
                self.store.put(key, None)
        elif not seen:
            self.store.put(key, {"since": time.time(), "told": False})
        elif not seen["told"] and time.time() - seen["since"] > LAG_SEC:
            self.store.put(key, {**seen, "told": True})
            self.store.tell(f"{peer} 的 claude-hub 超过一天没跟上新版。要在那台电脑的仓库目录里运行一次：git pull && ./install.sh update")

    def start_updater(self) -> None:
        r = subprocess.run(["launchctl", "kickstart", f"gui/{os.getuid()}/{UPDATER}"], capture_output=True, text=True, timeout=30)
        if r.returncode:
            raise HubError(f"启动更新任务：系统拒绝了（{r.stderr.strip()}）")
        self.store.event("update", "发现新版，开始更新")

    def take_result(self, peer: str, task: dict, b: dict) -> None:
        got = [str(files.get(r, HOME / "files" / task["id"][:8])) for r in b["files"]]
        tail = f"\n文件：{'、'.join(got)}" if got else ""
        self.store.tell(f"{peer} 那边{'做完了' if b['ok'] else '没做成'}「{task['text'][:30]}」：\n{b['text']}{tail}")

    def judge(self, peer: str, b: dict) -> None:
        if not self.lease.is_super:
            raise HubError(f"{peer} 把任务 {b['ref'][:8]} 上报给我，但我现在不是 super admin")
        text = self.super.handle("escalate", f"{peer} 上报（任务 {b['ref'][:8]}）：{b['text']}")
        self.post("verdict", peer, {"ref": b["ref"], "text": text or "知道了，不用处理。"})

    # ---------- 发 ----------
    def _may_send(self, said_id: str, to: str) -> bool:
        """没派过，或者上次明确没做成。还在路上、做完了、被主人驳回的都不许再派。"""
        last = self.store.get(f"sent:{said_id}:{to}")
        if not last:
            return True
        t = self.store.one("SELECT state FROM tasks WHERE id=? AND dir='out'", (last,))
        return bool(t) and t["state"] == "failed"

    def do_send(self, a: dict) -> dict:
        to = member(self.roster, a["to"])["name"]
        if to == self.me:
            raise HubError("派活：对象是本机自己，直接在本机做就行")
        said = sorted(origin.pick(a["session_id"], a["msg_ids"] or None), key=lambda s: s["ts"])
        dup = [s["id"] for s in said if not self._may_send(s["id"], to)]
        if dup:
            raise HubError(f"派活：这句话已经派给 {to} 过一次（{dup[0][:8]}），同一句话不重复派")
        text = "\n\n".join(s["text"] for s in said)
        if a["sure"]:
            latest = origin.pick(a["session_id"], None)[0]
            if latest["id"] in [s["id"] for s in said]:
                raise HubError("派活：--sure 要等人回答之后才能用，现在人还没有回答")
        else:
            v = self.admin.review_send(text, to)
            if not (v["dispatch"] and v["sure"] and v["to"] == to):
                ids = " ".join(f"--msg {s['id'][:8]}" for s in said)
                return {"ok": False, "code": 3, "text": f"admin 拿不准：{v['why']}\n先问人是不是要派给 {to}；"
                                                        f"人确认后运行：hub send --to {to} {ids} --sure"}
        refs = [files.put(Path(p), to) for p in a["files"]]
        m = make_msg("task", self.me, to, {"text": text, "files": refs})
        self.store.add_task(m["id"], "out", to, text, "sent")
        for s in said:
            self.store.put(f"sent:{s['id']}:{to}", m["id"])
        self.store.event("send", f"我 → {to} 派活 {m['id'][:8]}：{text[:200]}")
        self.bus.send(m)
        beat = self.beats.get(to)
        away = "" if beat and time.time() - beat["ts"] < self.cfg["takeover_sec"] else f"（{to} 现在不在线，上线后会收到）"
        return {"ok": True, "code": 0, "text": f"已派给 {to}，任务 {m['id'][:8]}{away}"}

    def do_again(self, a: dict) -> dict:
        t = self.store.one("SELECT * FROM tasks WHERE dir='in' AND state='approval_timeout' AND id LIKE ?", (a["id"] + "%",))
        if not t:
            raise HubError(f"重新审批：没有审批超时的任务 {a['id']}")
        self.store.set_task(t["id"], state="received")
        return {"ok": True, "code": 0, "text": f"已重新请求批准任务 {t['id'][:8]}"}

    def serve(self, r: dict) -> None:
        try:
            ops = {"send": self.do_send, "again": self.do_again}
            if r["op"] not in ops:
                raise HubError(f"命令行请求：不认识 {r['op']}")
            reply = ops[r["op"]](json.loads(r["args"]))
        except HubError as e:
            reply = {"ok": False, "code": 1, "text": str(e)}
        except Exception as e:  # 线程边界：命令行在等，必须给回音
            log("hub", traceback.format_exc())
            reply = {"ok": False, "code": 1, "text": f"后台程序出错：{type(e).__name__}: {e}"}
        self.store.run("UPDATE requests SET reply=? WHERE id=?", (json.dumps(reply, ensure_ascii=False), r["id"]))

    # ---------- 干活 ----------
    def do_task(self, task: dict) -> None:
        opened = access.folders()
        if not opened:
            return self.finish(task, False, "对方没有开放任何文件夹，做不了。")
        retried, approved = False, set()
        while True:
            p = self.admin.plan(task, opened)
            if not p["folder"]:
                return self.finish(task, False, f"对方开放的文件夹里没有适合做这件事的：{p['why']}")
            folder = p["folder"]
            how = access.decide(task["peer"], folder)
            if how == "deny":
                return self.finish(task, False, "对方没有开放这个文件夹。")
            if how == "ask" and folder not in approved:  # 批的是「这件事在这个文件夹做」，重试换了文件夹要重新批
                self.status(task, "waiting_approval")
                got = gate.ask(task, folder, p["model"],
                               self.cfg["approval_timeout_sec"])
                if got != "approved":
                    state = "rejected" if got == "rejected" else "approval_timeout"
                    if state == "approval_timeout":
                        self.store.tell(f"{task['peer']} 派来的「{task['text'][:30]}」你没来得及批。想做的话告诉我（任务 {task['id'][:8]}）。")
                    return self.status(task, state)
                approved.add(folder)
            with self.folder_guard:
                lock = self.folder_locks.setdefault(folder, threading.Lock())
            with lock:  # 同一个文件夹一次只做一件，免得互相改乱
                self.store.set_task(task["id"], folder=folder, model=p["model"], desktop=int(bool(p["desktop"])))
                self.status(task, "running")
                r = self.work(task, folder, p["model"], opened)
            if r["ok"]:
                if p["desktop"]:
                    self.bg("放进桌面端", run.to_desktop, r["session_id"], folder)
                return self.finish(task, True, r["text"], r["out"])
            self.store.event("error", f"任务 {task['id'][:8]} 失败：{r['text'][:300]}")
            v = self.admin.trouble(task, r["text"])
            if v["action"] == "retry" and not retried:
                retried = True
                continue
            if v["action"] == "escalate":
                self.escalate(task, f"{r['text'][:500]}\nadmin 的判断：{v['why']}")
            return self.finish(task, False, r["text"], r["out"])

    def work(self, task: dict, folder: str, model: str, opened: list) -> dict:
        rwx = next(f["rwx"] for f in sorted(opened, key=lambda f: -len(f["path"]))
                   if folder == f["path"] or folder.startswith(f["path"].rstrip("/") + "/"))
        # 以前的任务可能把这里换成指向外面的软链接，骗没有沙盒的后台程序去写，所以先核对
        root = Path(folder) / ".claude-hub"
        box, out = root / task["id"][:8], root / task["id"][:8] / "out"
        if not root.is_symlink():
            out.mkdir(parents=True, exist_ok=True)
        if root.is_symlink() or access.canon(out) != str(out):
            raise HubError(f"准备交付目录：{out} 不是真实路径，可能被换成了指向别处的软链接")
        got = [str(files.get(r, box / "in")) for r in self.store.get(f"files:{task['id']}", [])]
        r = run.work({**task, "files": got, "out_dir": str(out)}, folder, rwx, model, self.cfg,
                     lambda sid: self.store.set_task(task["id"], session_id=sid))
        r["out"] = [p for p in sorted(out.iterdir()) if p.is_file() and not p.is_symlink()]
        return r

    def finish(self, task: dict, ok: bool, text: str, out=()) -> None:
        refs = [files.put(p, task["peer"]) for p in out]
        self.store.set_task(task["id"], state="done" if ok else "failed", result=text)
        self.store.event("task", f"{task['peer']} 的任务 {task['id'][:8]} {'完成' if ok else '失败'}")
        self.post("result", task["peer"], {"ref": task["id"], "ok": ok, "text": text, "files": refs})
        self.store.tell(f"{task['peer']} 派来的「{task['text'][:30]}」{'做完了' if ok else '没做成'}，结果已发回。")

    def escalate(self, task: dict, text: str) -> None:
        with self.lease_lock:
            boss = self.lease.current()
        if not boss:
            return self.store.tell(f"任务 {task['id'][:8]} 出了问题，现在没有 super admin 可以上报：{text[:200]}")
        if boss == self.me:
            said = self.super.handle("escalate", f"本机上报（任务 {task['id'][:8]}）：{text}")
            if said:
                self.store.tell(f"super admin 说：{said}")
        else:
            self.post("escalate", boss, {"ref": task["id"], "text": text})

    # ---------- 心跳、接替、巡检 ----------
    def tick_lease(self) -> None:
        with self.lease_lock:
            act = self.lease.tick()
            off = set(self.lease.offline())
        if act == "become":
            self.store.event("super", "本机接任 super admin")
            self.super_starting = True
            self.bg("启动 super admin", self.start_super)
        elif act == "step_down":
            self.store.event("super", "本机卸任 super admin")
            self.bg("停下 super admin", self.super.stop)
        if off != self.known_offline:
            gone, back = off - self.known_offline, self.known_offline - off
            self.known_offline = off
            for n in gone:
                self.store.event("offline", f"{n} 掉线")
                if self.lease.is_super and self.super.ok():
                    self.bg("处理掉线", self.on_offline, n)
            for n in back:
                self.store.event("online", f"{n} 上线")

    def start_super(self) -> None:
        try:
            self.super.start()
        except HubError:
            with self.lease_lock:
                self.lease.can_serve = False  # 起不来就让给下一位；重启后台程序后才会再参选
            raise
        finally:
            self.super_starting = False

    def on_offline(self, name: str) -> None:
        n = self.store.one("SELECT COUNT(*) c FROM tasks WHERE dir='out' AND peer=? AND state NOT IN "
                           "('done','failed','rejected')", (name,))["c"]
        said = self.super.handle("offline", f"{name} 掉线；本机派给 {name} 的任务还有 {n} 个没结束。")
        if said:
            self.store.tell(said)

    def beat(self) -> None:
        with self.lease_lock:
            is_super = self.lease.is_super
        with self.roster_lock:
            mark = rosters.fingerprint(self.roster)
        ver = {"ver": self.version} if self.version else {}
        self.bus.beat(make_msg("beat", self.me, "*", {**ver, "roster": mark, "admin_ok": self.admin.ok(), "is_super": is_super,
                                                      "super_ok": self.super.ok() or self.super_starting if is_super else True}))

    def patrol(self) -> None:
        since = self.store.get("patrol_event", 0)
        ev = self.store.rows("SELECT * FROM events WHERE id>? ORDER BY id LIMIT 200", (since,))
        for line in self.admin.patrol(ev, dict(self.beats)):
            self.store.tell(line)
        if ev:
            self.store.put("patrol_event", ev[-1]["id"])

    # ---------- 起停 ----------
    def recover(self) -> None:
        """上次没跑完就停了：没开工的重排，开了工的不重做（怕做两遍），如实告诉对方。"""
        self.store.run("UPDATE tasks SET state='received' WHERE dir='in' AND state IN ('planning','waiting_approval')")
        for t in self.store.rows("SELECT * FROM tasks WHERE dir='in' AND state='running'"):
            self.finish(t, False, "对方的后台程序中途重启，这件事做到一半停了，没有自动重做。")
        # 命令行等不到上次的回音了
        self.store.run("UPDATE requests SET reply=? WHERE reply IS NULL",
                       (json.dumps({"ok": False, "code": 1, "text": "后台程序刚重启，请重试"}, ensure_ascii=False),))

    def loop(self) -> None:
        self.bus.start()
        self.recover()
        self.bg("启动 admin", self.admin.start)
        next_beat = next_alive = 0.0
        next_patrol = time.time() + self.cfg["patrol_sec"]
        patrolling = None
        served = set()
        while not self.halt.is_set():
            now = time.time()
            if now >= next_alive:
                self.store.put("alive", now)
                next_alive = now + 2
            for r in self.store.rows("SELECT * FROM requests WHERE reply IS NULL ORDER BY created"):
                if r["id"] not in served:
                    served.add(r["id"])
                    threading.Thread(target=self.serve, args=(r,), daemon=True).start()
            if self.admin.ok():
                for t in self.store.rows("SELECT * FROM tasks WHERE dir='in' AND state='received' ORDER BY created"):
                    self.store.set_task(t["id"], state="planning")
                    self.bg(f"处理 {t['peer']} 派来的任务 {t['id'][:8]}", self.guard_task, t)
                if now >= next_patrol and not (patrolling and patrolling.is_alive()):
                    next_patrol = now + self.cfg["patrol_sec"]
                    patrolling = threading.Thread(target=self.safe_patrol, daemon=True)
                    patrolling.start()
            if now >= next_beat:
                next_beat = now + self.cfg["heartbeat_sec"]
                self.bg("发心跳", self.beat)
            self.tick_lease()
            self.halt.wait(0.3)
        self.bus.stop()
        self.admin.stop()
        self.super.stop()

    def safe_patrol(self) -> None:
        try:
            self.patrol()
        except HubError as e:
            log("hub", f"巡检失败：{e}")
            self.store.event("error", f"巡检失败：{e}")

    def guard_task(self, t: dict) -> None:
        try:
            self.do_task(t)
        except Exception as e:
            self.finish(t, False, f"对方那边出错了，没做成：{e}")
            raise


def main() -> None:
    try:
        hub = Hub()
    except HubError as e:
        log("hub", f"启动失败：{e}")
        sys.exit(1)
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: hub.halt.set())
    log("hub", f"启动：{hub.me}，数据目录 {re.sub('^' + re.escape(str(Path.home())), '~', str(HOME))}")
    hub.loop()
    log("hub", "已停止")


if __name__ == "__main__":
    main()
