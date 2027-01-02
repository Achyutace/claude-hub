"""公共底座：路径、配置、名册、台账、消息格式。只用标准库，Python 3.9 以上。

各模块只依赖本文件和 docs/protocol.md 里写明的接口，不互相窥探内部。
"""
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path

HOME = Path(os.environ.get("CLAUDE_HUB_HOME", Path.home() / ".claude-hub"))  # 模拟两个人时指到不同目录


class HubError(Exception):
    """一切预期内的失败。信息要写清：哪一步、遇到什么、本来期望什么。"""


def log(who: str, text: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{who}] {text}", file=sys.stderr, flush=True)


# ---------- 配置与名册 ----------
CONFIG_KEYS = {
    "me": str, "server": str, "token_file": str, "claude_bin": str, "python": str,
    "admin_model": str, "super_model": str, "worker_model": str,
    "approval_cmd": list, "approval_timeout_sec": int,
    "heartbeat_sec": int, "stepdown_sec": int, "takeover_sec": int, "patrol_sec": int,
    "resend_sec": int, "task_timeout_sec": int, "resident_max_turns": int,
    "worker_network_allow": list, "worker_extra_read": list, "update_repo": str,
}


def _load(path: Path, what: str) -> dict:
    if not path.is_file():
        raise HubError(f"读取{what}：{path} 不存在，先运行安装命令")
    try:
        return json.loads(path.read_text())
    except ValueError as e:
        raise HubError(f"读取{what}：{path} 不是合法 JSON（{e}）")


def load_config() -> dict:
    cfg = _load(HOME / "config.json", "配置")
    for k, t in CONFIG_KEYS.items():
        if k not in cfg:
            raise HubError(f"读取配置：{HOME / 'config.json'} 缺少 {k}")
        if not isinstance(cfg[k], t):
            raise HubError(f"读取配置：{k} 应为 {t.__name__}，实际是 {type(cfg[k]).__name__}")
    return cfg


# 起 claude 时只带这些，不带 CLAUDE* 会话变量，免得认错会话
ENV_KEYS = ("HOME", "PATH", "USER", "LANG", "TMPDIR", "SHELL")


def claude_env() -> dict:
    """起 claude 用的环境。本机的 Claude 接第三方模型（如 DeepSeek）时，再加上安装时记下的地址和密钥。"""
    env = {k: os.environ[k] for k in ENV_KEYS if k in os.environ}
    f = HOME / "claude_env.json"
    if f.is_file():
        env.update(_load(f, "第三方模型设置"))
        env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"  # 会话里跑的命令看不到密钥
    return env


def load_roster() -> dict:
    """{"beat_topic": str, "members": [{"name","aliases":[...],"pubkey","inbox_topic"}]}；members 的先后就是接任顺序。"""
    r = _load(HOME / "roster.json", "名册")
    for m in r["members"]:
        for k in ("name", "aliases", "pubkey", "inbox_topic"):
            if k not in m:
                raise HubError(f"读取名册：成员 {m.get('name', '?')} 缺少 {k}")
    return r


def member(roster: dict, name: str) -> dict:
    for m in roster["members"]:
        if name == m["name"] or name in m["aliases"]:
            return m
    raise HubError(f"查名册：没有叫「{name}」的成员，现有 {[m['name'] for m in roster['members']]}")


# ---------- 消息 ----------
# 类型 → body 必有字段。只有 task 会触发开工；其余类型永远不会。
TYPES = {
    "task": {"text", "files"},            # 人说的原文（一字不改）、附件引用列表
    "ack": {"ref"},                       # 已收到并落盘
    "status": {"ref", "state", "text"},   # 进展：waiting_approval / running / rejected / approval_timeout
    "result": {"ref", "ok", "text", "files"},
    "beat": {"admin_ok", "is_super", "super_ok"},
    "escalate": {"ref", "text"},          # admin 上报给现任 super
    "verdict": {"ref", "text"},           # super 的答复
    "roster": {"members", "removed"},     # 我这里的名册，对方并进自己的
}
SIGNED_FIELDS = ("v", "id", "type", "from", "to", "ts", "body")


def make_msg(type_: str, from_: str, to: str, body: dict) -> dict:
    m = {"v": 1, "id": str(uuid.uuid4()), "type": type_, "from": from_, "to": to, "ts": time.time(), "body": body}
    check_msg(m)
    return m


def check_msg(m: dict) -> None:
    missing = [k for k in SIGNED_FIELDS if k not in m]
    if missing:
        raise HubError(f"检查消息：缺少字段 {missing}")
    if m["v"] != 1:
        raise HubError(f"检查消息：格式版本 {m['v']}，本机只认 1，两边程序版本不一致")
    if m["type"] not in TYPES:
        raise HubError(f"检查消息：不认识的类型 {m['type']}")
    lack = TYPES[m["type"]] - set(m["body"])
    if lack:
        raise HubError(f"检查消息：{m['type']} 的正文缺少 {sorted(lack)}")


def signed_bytes(m: dict) -> bytes:
    """被签名的内容。两边必须逐字节一致。"""
    return json.dumps({k: m[k] for k in SIGNED_FIELDS}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


# ---------- 台账 ----------
SCHEMA = """
CREATE TABLE IF NOT EXISTS msgs(          -- 收发的全部消息，按编号去重
  id TEXT PRIMARY KEY, dir TEXT NOT NULL, -- in / out
  type TEXT NOT NULL, peer TEXT NOT NULL, ts REAL NOT NULL, raw TEXT NOT NULL,
  acked INTEGER NOT NULL DEFAULT 0, tries INTEGER NOT NULL DEFAULT 0, last_try REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS tasks(         -- 每个派活一行，收到的和发出的都记
  id TEXT PRIMARY KEY, dir TEXT NOT NULL, peer TEXT NOT NULL, text TEXT NOT NULL,
  state TEXT NOT NULL, folder TEXT, model TEXT, desktop INTEGER NOT NULL DEFAULT 0,
  session_id TEXT, result TEXT, created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS requests(      -- 命令行 → 后台程序的请求；后台程序写回 reply
  id TEXT PRIMARY KEY, op TEXT NOT NULL, args TEXT NOT NULL, reply TEXT, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS news(          -- 要让前台 info 说的话，说过就标记
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, created REAL NOT NULL, told INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events(        -- 流水，巡检时把新增部分给 admin 看
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""
# 收到的任务：received → planning → waiting_approval → running → done / failed / rejected / approval_timeout
# 发出的任务：sent → acked → （对方 status 里的状态）→ done / failed / rejected / approval_timeout


class Store:
    """台账。多线程共用一个实例；命令行进程各开各的。"""

    def __init__(self, path: "Path | None" = None):
        path = path or HOME / "hub.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=15, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.RLock()
        with self._lock:
            self._db.executescript(SCHEMA)

    def run(self, sql: str, args=()) -> int:
        """写。返回影响的行数。"""
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def rows(self, sql: str, args=()) -> list:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def one(self, sql: str, args=()):
        r = self.rows(sql, args)
        return r[0] if r else None

    def add_msg(self, dir_: str, m: dict) -> bool:
        """落盘一条消息。返回 False = 编号已存在（重复）。"""
        peer = m["from"] if dir_ == "in" else m["to"]
        return self.run("INSERT OR IGNORE INTO msgs(id,dir,type,peer,ts,raw) VALUES(?,?,?,?,?,?)",
                        (m["id"], dir_, m["type"], peer, m["ts"], json.dumps(m, ensure_ascii=False))) == 1

    def add_task(self, id_: str, dir_: str, peer: str, text: str, state: str) -> bool:
        now = time.time()
        return self.run("INSERT OR IGNORE INTO tasks(id,dir,peer,text,state,created,updated) VALUES(?,?,?,?,?,?,?)",
                        (id_, dir_, peer, text, state, now, now)) == 1

    def set_task(self, id_: str, **fields) -> None:
        cols = ",".join(f"{k}=?" for k in fields)
        if self.run(f"UPDATE tasks SET {cols},updated=? WHERE id=?", (*fields.values(), time.time(), id_)) != 1:
            raise HubError(f"更新任务：台账里没有 {id_}")

    def event(self, kind: str, text: str) -> None:
        self.run("INSERT INTO events(ts,kind,text) VALUES(?,?,?)", (time.time(), kind, text))

    def tell(self, text: str) -> None:
        """排一句话给前台 info。"""
        self.run("INSERT INTO news(text,created) VALUES(?,?)", (text, time.time()))

    def get(self, k: str, default=None):
        r = self.one("SELECT v FROM kv WHERE k=?", (k,))
        return json.loads(r["v"]) if r else default

    def put(self, k: str, v) -> None:
        self.run("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v, ensure_ascii=False)))
