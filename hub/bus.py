"""收发：订阅自己的收件频道和心跳频道，先落盘再回执；发件箱留到收到回执为止。

不丢的保证只靠一条：没回 ack 的消息，发送方会一直用同一编号重发。
所以收到时任何一步失败（验签、取附件、落盘）都不回 ack，直接丢下等重发。
不怕重复的保证：msgs 表按编号去重。
in 行的 acked 列表示「已经交给上层」，交接失败或中途断电的，由重发线程补交。
"""
import json
import sqlite3
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

from . import core, sign
from .core import HubError, check_msg, log, make_msg, member
from .ntfy import MAX_FILE, Client, NtfyError

MAX_INLINE = 3800       # 字节；ntfy 正文上限 4096，留余量
SILENCE = 150           # 秒；服务器每 45 秒发一次 keepalive，超过这么久没动静就当断了
BACKOFF = (1, 2, 5, 15, 30, 60)
MSG_TAG = "hub-msg"     # 装着整条消息的附件；files.py 传的文件用别的标签，这里不理会
MAX_HANDOVERS = 5       # 同一条消息交给上层最多试几次
REACK_GAP = 30          # 秒；攒了很多份重发时，同一条不必每份都回执


class Bus:
    def __init__(self, cfg: dict, roster: dict, store, on_msg):
        self.cfg, self.roster, self.store, self.on_msg = cfg, roster, store, on_msg
        self.me = member(roster, cfg["me"])
        self.net = Client.from_config(cfg)
        self._halt, self._kick = threading.Event(), threading.Event()
        self._stream, self._heard = None, 0.0
        self._last_ack, self._seen = {}, deque(maxlen=1000)
        self._hand_lock = threading.Lock()
        self._threads = []

    # ---------- 起停 ----------
    def start(self) -> None:
        for name, fn in (("bus-recv", self._recv_loop), ("bus-send", self._send_loop)):
            t = threading.Thread(target=self._guard, args=(name, fn), name=name, daemon=True)
            self._threads.append(t)
            t.start()

    def stop(self) -> None:
        self._halt.set()
        self._kick.set()
        s = self._stream
        if s:
            s.close()
        for t in self._threads:
            if t is not threading.current_thread():
                t.join(timeout=25)

    def connected(self) -> bool:
        return self._stream is not None and time.time() - self._heard < SILENCE

    def _guard(self, name: str, fn) -> None:
        """线程边界：意外错误（如磁盘写满）要让人看见，然后接着跑，不能让收发悄悄停掉。"""
        while not self._halt.is_set():
            try:
                fn()
            except Exception as e:
                self._complain(name, f"收发出错（{name}）：{type(e).__name__}: {e}")
                self._halt.wait(10)

    def _complain(self, key: str, text: str) -> None:
        """记日志和流水；同一类问题只告诉主人一次，恢复后才会再说。"""
        log("bus", text)
        try:
            self.store.event("error", text)
            if self.store.get(f"bus.told.{key}") is None:
                self.store.put(f"bus.told.{key}", text)
                self.store.tell(text)
        except Exception as e:  # 台账本身写不了时，日志是唯一出口
            log("bus", f"连台账也写不进去：{type(e).__name__}: {e}")

    def _recovered(self, key: str) -> None:
        self.store.run("DELETE FROM kv WHERE k=?", (f"bus.told.{key}",))

    # ---------- 发 ----------
    def send(self, m: dict) -> None:
        """落盘后马上返回，由发送线程立刻发出，不让调用方等网络。"""
        if member(self.roster, m["to"])["name"] != m["to"]:
            raise HubError(f"发送：收件人要写正式名字，不能写别名 {m['to']}")
        if m["to"] == self.me["name"] or m["from"] != self.me["name"]:
            raise HubError(f"发送：只能由本机（{self.me['name']}）发给别人，实际是 {m['from']} → {m['to']}")
        if m["type"] == "beat":
            raise HubError("发送：心跳要用 beat()")
        m = sign.sign(m)
        if len(self._encode(m)) > MAX_FILE:
            raise HubError("发送：消息超过 20M，太长的内容请放进文件")
        if not self.store.add_msg("out", m):
            raise HubError(f"发送：编号 {m['id']} 已经用过")
        self._kick.set()

    def beat(self, m: dict) -> None:
        """发一次心跳。发不出去只记日志：断线由 connected() 和对方的接替规则体现，不必每分钟报一次错。"""
        body = self._encode(sign.sign(m))
        if len(body) > MAX_INLINE:
            raise HubError(f"发心跳：内容有 {len(body)} 字节，超过 {MAX_INLINE}")
        try:
            self.net.publish(self.roster["beat_topic"], body, {"Cache": "no"}, timeout=10)
        except NtfyError as e:
            log("bus", f"心跳没发出去：{e}")

    @staticmethod
    def _encode(m: dict) -> bytes:
        return json.dumps(m, ensure_ascii=False, separators=(",", ":")).encode()

    def _publish(self, m: dict) -> None:
        topic, body = member(self.roster, m["to"])["inbox_topic"], self._encode(m)
        if len(body) <= MAX_INLINE:
            self.net.publish(topic, body)
            return
        with tempfile.NamedTemporaryFile(dir=str(core.HOME), prefix=".out-") as f:
            f.write(body)
            f.flush()
            self.net.attach(topic, Path(f.name), MSG_TAG)

    def _send_loop(self) -> None:
        fails = 0
        while not self._halt.is_set():
            self._kick.clear()
            self._hand_over_pending()
            wait = 5.0
            due = self.store.rows("SELECT id,type,peer,raw FROM msgs WHERE dir='out' AND acked=0 AND (tries=0 OR last_try<?) "
                                  "ORDER BY ts", (time.time() - self.cfg["resend_sec"],))
            for r in due:
                if self._halt.is_set():
                    return
                try:
                    self._publish(json.loads(r["raw"]))
                except HubError as e:
                    if self._passing(e):
                        wait = BACKOFF[min(fails, len(BACKOFF) - 1)]
                        fails += 1
                        log("bus", f"没发出去，{wait} 秒后再试：{e}")
                        break
                    # 被明确拒绝的不会自己好：告诉主人，这条按重发间隔再试，不挡后面发给别人的
                    self._complain(f"refused.{r['peer']}", f"发给 {r['peer']} 的消息发不出去：{e}")
                else:
                    self._recovered(f"refused.{r['peer']}")
                self._mark_sent(r)
                fails = 0
            # 失败后老老实实等够；平时有新消息就立刻醒
            (self._halt if fails else self._kick).wait(wait)

    @staticmethod
    def _passing(e: HubError) -> bool:
        """过一会儿自己会好的：没连上、服务器出错、限流。"""
        return isinstance(e, NtfyError) and (e.status is None or e.status >= 500 or e.status == 429)

    def _mark_sent(self, r: dict) -> None:
        self.store.run("UPDATE msgs SET tries=tries+1,last_try=?,acked=? WHERE id=?",
                       (time.time(), int(r["type"] == "ack"), r["id"]))

    # ---------- 收 ----------
    def _recv_loop(self) -> None:
        fails = 0
        topics = [self.me["inbox_topic"], self.roster["beat_topic"]]
        while not self._halt.is_set():
            try:
                # 用服务器时间续收：按编号续收时，编号一旦过了 48 小时缓存就查不到
                self._stream = self.net.stream(topics, str(self.store.get("bus.since", "all")), SILENCE)
                self._heard = time.time()
                if self._halt.is_set():
                    return self._stream.close()
                for ev in self._stream:
                    self._heard = time.time()
                    if ev.get("event") == "open":
                        self._recovered("denied")
                        self._kick.set()  # 网络通了，积压的马上发
                        continue
                    if ev.get("event") == "message" and ev["id"] not in self._seen:
                        self._on_event(ev)
                        self._seen.append(ev["id"])
                    fails = 0  # 真的收到东西才算连稳，免得「一连上就断」时每秒重连
            except NtfyError as e:
                if self._halt.is_set():
                    return
                wait = BACKOFF[min(fails, len(BACKOFF) - 1)]
                fails += 1
                log("bus", f"{e}；{wait} 秒后重连")
                # 真服务器上见过一次刚连上就回 403、1 秒后自己好的，所以连着三次才惊动主人
                if e.status in (401, 403) and fails >= 3:
                    self._complain("denied", f"服务器不让我收消息，要检查 ntfy 账号和 token：{e}")
                self._halt.wait(wait)
            finally:
                if self._stream:
                    self._stream.close()
                self._stream = None

    def _on_event(self, ev: dict) -> None:
        inbox = ev.get("topic") == self.me["inbox_topic"]
        if inbox and ev.get("attachment") and MSG_TAG not in ev.get("tags", []):
            pass  # files.py 传来的文件，凭消息里的引用去取
        else:
            try:
                m = self._decode(ev)
                self._accept(m) if inbox else self._accept_beat(m)
            except sqlite3.OperationalError:
                raise  # 磁盘满、台账被锁：不推进进度，过会儿重收
            except HubError as e:
                if self._passing(e):
                    raise  # 取附件时网络断了，同上
                log("bus", f"丢弃一条消息：{e}")
                self.store.event("drop", f"丢弃一条发到 {ev.get('topic')} 的消息：{e}")
            except Exception as e:  # 意外的坏消息不能反复卡住后面的；没回执，对方会重发
                self._complain("bad", f"收到一条处理不了的消息，已丢弃：{type(e).__name__}: {e}")
        if inbox:  # 落盘之后才推进读取进度；心跳不缓存，不影响进度
            self.store.put("bus.since", max(ev["time"], self.store.get("bus.since", 0)))

    def _decode(self, ev: dict) -> dict:
        raw = ev.get("message", "")
        if ev.get("attachment"):
            with tempfile.TemporaryDirectory(dir=str(core.HOME), prefix=".in-") as d:
                p = Path(d) / "msg"
                self.net.download(ev["attachment"]["url"], p, MAX_FILE)
                raw = p.read_bytes()
        try:
            m = json.loads(raw)
            if not isinstance(m, dict):
                raise ValueError("不是一个对象")
            check_msg(m)
        except (ValueError, TypeError) as e:
            raise HubError(f"解析消息：格式不对（{e}）")
        sign.verify(m, self.roster)
        return m

    def _accept_beat(self, m: dict) -> None:
        if m["type"] != "beat":
            raise HubError(f"心跳频道里出现了 {m['type']}，来自 {m['from']}")
        self._call(m)

    def _accept(self, m: dict) -> None:
        if m["to"] != self.me["name"]:
            raise HubError(f"{m['from']} 发给 {m['to']} 的消息到了我（{self.me['name']}）的收件频道")
        if m["type"] == "beat" or m["from"] == self.me["name"]:
            raise HubError(f"收件频道里不该有 {m['from']} 发的 {m['type']}")
        if m["type"] == "ack":
            hit = self.store.run("UPDATE msgs SET acked=1 WHERE id=? AND dir='out' AND peer=? AND acked=0",
                                 (m["body"]["ref"], m["from"]))
            if hit:
                self._call(m)
            return
        new = self.store.add_msg("in", m)
        self._ack(m)
        if new:
            self._hand_over(m)

    def _ack(self, m: dict) -> None:
        now = time.time()
        if now - self._last_ack.get(m["id"], 0) < REACK_GAP:
            return
        self._last_ack = {k: t for k, t in self._last_ack.items() if now - t < REACK_GAP}
        self._last_ack[m["id"]] = now
        self.send(make_msg("ack", self.me["name"], m["from"], {"ref": m["id"]}))

    # ---------- 交给上层 ----------
    def _call(self, m: dict) -> bool:
        try:
            self.on_msg(m)
            return True
        except Exception as e:  # 上层出错不能拖垮收发，但要让人看见
            self._complain("handler", f"处理 {m['from']} 发来的 {m['type']} 时出错：{type(e).__name__}: {e}")
            return False

    def _hand_over(self, m: dict) -> None:
        with self._hand_lock:
            r = self.store.one("SELECT acked,tries FROM msgs WHERE id=? AND dir='in'", (m["id"],))
            if r["acked"] or r["tries"] >= MAX_HANDOVERS:
                return
            if self._call(m):
                self.store.run("UPDATE msgs SET acked=1 WHERE id=?", (m["id"],))
                self._recovered("handler")
                return
            self.store.run("UPDATE msgs SET tries=tries+1,last_try=? WHERE id=?", (time.time(), m["id"]))
            if r["tries"] + 1 >= MAX_HANDOVERS:
                self.store.tell(f"{m['from']} 发来的一条 {m['type']}（{m['id'][:8]}）处理了 {MAX_HANDOVERS} 次都出错，已放弃，详情看日志")

    def _hand_over_pending(self) -> None:
        """补交：上次断电前落了盘但没交出去的，和交接时出错的（隔 30 秒再试）。"""
        for r in self.store.rows("SELECT raw FROM msgs WHERE dir='in' AND acked=0 AND tries<? AND last_try<? ORDER BY ts",
                                 (MAX_HANDOVERS, time.time() - 30)):
            self._hand_over(json.loads(r["raw"]))
