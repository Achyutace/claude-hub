# 接口约定（开发文档，给 AI 看）

共用代码在 `hub/core.py`（配置、名册、消息、台账），先读它。本文写各模块对外的函数和命令。**签名不许改；觉得必须改时报给 A0，不要自行改动或绕开。**

## 通则

- 只用标准库，Python 3.9 兼容（macOS 自带的是 3.9.6）。签名用系统的 `ssh-keygen -Y`。
- 预期内的失败抛 `core.HubError`，写清哪一步、遇到什么、期望什么。不吞异常，不用示例数据顶替，不静默回退。
- 数据目录 `CLAUDE_HUB_HOME`（默认 `~/.claude-hub`），权限 700。测试一律指到临时目录，不碰真实的。
- 数据目录布局：`config.json`、`roster.json`、`folders.json`、`token`、`keys/id_ed25519(.pub)`、`hub.db`、`admin/`、`super/`（两个常驻对话的工作目录）、`files/`（收到的附件）、`logs/`。
- 起 `claude` 子进程时用干净环境：只带 `HOME PATH USER LANG TMPDIR SHELL`，不能带 `CLAUDE*` 变量。
- 不许运行 `claude --bg`（包括加 `--help`，会真开会话）。测试用 `--model sonnet`，提示词尽量短。

## 两条路径

派活（发送方）：人对 info 说话 → info 认为是派给别人的 → `hub send --to bob` → 后台程序从会话记录取**人的原话** → 本机 admin 复核意图和对象 → 签名、入发件箱、发出。
info 和 admin 都只能指认「哪句人话」「发给谁」，写不了正文，所以 Claude 自己派不了活。

干活（接收方）：收到 → 验签、去重、落盘、回 ack → 本机 admin 选文件夹和模型 → 查权限 → 需要时审批 → 干活会话 → 结果发回 → 对方 info 说一句。

## 模块

### `hub/sign.py`（A1）
- `keygen(home: Path) -> str`：生成钥匙，返回公钥一行；已存在则报错。
- `sign(m: dict) -> dict`：返回带 `sig` 的新字典，签 `core.signed_bytes(m)`，命名空间 `claude-hub`。
- `verify(m: dict, roster: dict) -> None`：按 `m["from"]` 的公钥验，不对抛 `HubError`。

### `hub/origin.py`（A1）
- `said(session_id: str, limit: int = 10) -> list[dict]`：该会话里人说过的话，新的在前，每条 `{"id","ts","text"}`。只认会话记录中 `type=user`、`origin.kind=="human"`、非侧链的条目；正文只取文字块，一字不改。
- `pick(session_id: str, ids: list[str] | None) -> list[dict]`：`ids` 为空取最新一条；给了就按给的取，找不到或不是人说的抛 `HubError`。编号允许用前 8 位。
- 会话记录在 `~/.claude/projects/*/<session_id>.jsonl`，根目录可用环境变量 `CLAUDE_HUB_TRANSCRIPTS` 覆盖供测试。

### `hub/bus.py`（A1）
- `class Bus(cfg, roster, store, on_msg)`：`on_msg(m)` 在新消息验签、去重、落盘之后调用（在 bus 自己的线程里，调用方须快速返回）。
- `start()`：开收件线程（订阅自己的收件频道和心跳频道，断线续连，重启按时间续收、按编号去重）和重发线程。`stop()`。`connected() -> bool`。
- `send(m)`：签名、落盘为 out、立即尝试发；失败不抛，留给重发线程。除 `ack`、`beat` 外都等 ack，没收到就每 `resend_sec` 用同一编号重发。
- `beat(m)`：发心跳频道，不落盘、不重发。收到的心跳（含自己的回声）验签后直接交 `on_msg`。
- 收到非 `ack`、`beat` 的消息自动回 `ack`；重复的也要再回一次 ack，但不再调 `on_msg`。收到 `ack` 时把对应消息标记 `acked`。`to` 不是自己的丢弃并记事件。
- 单条超过 3800 字节时，整条消息走 ntfy 附件，接收端自动取回，上层无感。

### `hub/files.py`（A1）
- `put(path: Path, to: str) -> dict`：返回引用 `{"via","name","size",...}`。`via` 目前有 `ntfy`（≤ 20M）、`croc`（更大）。
- `get(ref: dict, dest_dir: Path) -> Path`：取回；文件名要去掉路径成分，重名加序号，核对大小和 sha256。
- 新传输方式 = 在 `CARRIERS` 字典加一对函数。

### `hub/access.py`（A2）
`folders.json`：`{"folders":[{"path":"/绝对路径","rwx":"rwx","auto":["alice"]}]}`。没列出的一律不开放。`auto` 里的人免审批。
- `open_folder(path, rwx="rwx")`、`close_folder(path)`、`set_auto(path, who, on: bool)`、`folders() -> list[dict]`。
- 不许开放：主目录本身、`/`、数据目录、`~/.ssh`、`~/.claude`、`~/Library`，以及包含它们的上级目录。路径先解析软链接。
- `decide(who: str, folder: str) -> str`：`"auto"`（免审批）/ `"ask"` / `"deny"`（没开放）。`folder` 可以是开放文件夹的子目录。

### `hub/roster.py`
- 心跳带名册指纹 `roster`；指纹不同就发 `roster` 消息（`{"members","removed"}`）。由现任 super admin 汇总分发：只在一方是 super 时发；还没有 super、或对方自称 super 而本机不认识现任时也发，同一对指纹只发一次。旧版心跳没有指纹，不发。
- `merge`：成员取并集，移出的（按公钥）取并集，移出压过登记；顺序（接任顺序）按加入时间 `since` 排，旧名册没有就按位置当作 1、2、3。合并与先后无关，不依赖谁是 super。同步不许改已有成员的名字和公钥，也不许移出本机，只告诉主人。
- 就地更新，不重启后台程序，正在做的任务不受影响。

### 自动更新
- `installer.py auto-update`：launchd 任务 `com.claude-hub.update` 每天 5:00 跑。源码用单独的一份（`~/.local/share/claude-hub-src`），拉取后运行其中的 `install.sh update`。已装的提交时间不早于远端就不动；等正在做的任务结束；失败告诉主人，同一原因只说一次。
- `VERSION`（程序目录）= `[提交时间, 提交编号]`，随心跳的 `ver` 发出。听到现任 super 的版本更新，就启动本机的更新任务（同一版只试一次）；super 听到别人的更新也一样。super 发现谁落后超过一天，告诉自己的主人。
- 心跳只能触发「去官方仓库看一眼」，不能指定从哪里下载。

### `hub/talks.py`
`export(folder, dest) -> int`：把 cwd 在这个文件夹里的 Claude 对话抽成纯文字（人和 Claude 说的话，不含工具输入输出和子代理），放进任务的临时目录，任务结束一起删掉。原始记录不放开。

### `hub/gate.py`（A2）
- `ask(task: dict, folder: str, model: str, timeout: int) -> str`：运行 `approval_cmd`，返回 `"approved"` / `"rejected"` / `"timeout"`。
- 审批命令约定：标准输入收到 JSON `{"id","from","text","folder","model","timeout"}`；退出码 0 批准、1 驳回、2 超时，其他抛 `HubError`。
- `approvers/dialog.py`（系统弹窗）、`approvers/pizhezi.py`（包一层 [批折子](https://github.com/Achyutace/pizhezi) 的 `ask_owner.py`，路径从环境变量或参数来；它的驳回和超时退出码都是 1，要靠它的输出区分）。

### `hub/run.py`（A2）
- `work(task: dict, folder: str, rwx: str, model: str, cfg: dict, on_start) -> dict`：起干活会话，正文原样作为提示词；`on_start(session_id)` 开始时回调；返回 `{"ok","text","session_id","cost"}`。超时杀掉整个进程组并返回 `ok=False`。
- `to_desktop(session_id, folder)`：放进桌面端侧边栏。失败抛 `HubError`，不影响任务结果。
- 权限已实测有效的写法（2026-12-26）：`--permission-mode dontAsk --strict-mcp-config --setting-sources project`，加 `--settings`：
  ```json
  {"permissions":{"allow":["Read(//开放目录/**)","Edit(//开放目录/**)","Write(//开放目录/**)","Glob","Grep","Bash"],
                  "deny":["Read(//数据目录/**)"]},
   "sandbox":{"enabled":true,"failIfUnavailable":true,"autoAllowBashIfSandboxed":true,"allowUnsandboxedCommands":false,
     "filesystem":{"denyRead":["~/"],"allowRead":["/开放目录"],"allowWrite":["/开放目录"]}}}
  ```
  效果：目录内读写正常；目录外用命令或文件工具都读不到、写不进；默认不能联网（要放开的域名来自 `worker_network_allow`）；node、python、git 可用。`r` 只给读，`w` 加写，`x` 加 Bash。
  注意 `--setting-sources project` 会读开放目录里的项目设置，要确认项目设置放宽不了上面的限制；放得宽就改成不读。

### `hub/resident.py`（A9）
- `class Resident(name, model, system_prompt, cwd, allow_read: list[str], max_turns)`：一个一直活着的 `claude -p --input-format stream-json --output-format stream-json --verbose` 进程，标准输入追加消息即唤醒。空闲零消耗。
- `start()`、`stop()`、`alive() -> bool`、`ask(text, timeout=180) -> str`（串行，线程安全）、`ask_json(text, keys: set, timeout=180) -> dict`（格式不对就追问一次，再不对抛 `HubError`）、`cost() -> float`。
- 进程死了、连续两次超时或轮数到上限：换新对话，喂 `handover() -> str`（由使用方提供的回调，给近期台账摘要）。换不起来抛 `HubError`。
- 只给 `Read,Grep,Glob` 工具，不给 Bash、不给写。

### `hub/admin.py`、`prompts/admin.md`（A9）
- `class Admin(cfg, roster, store)`，内含一个 `Resident`。
- `review_send(text: str, to: str) -> dict`：`{"dispatch": bool, "to": 名字或 None, "sure": bool, "why": str}`。
- `plan(task: dict, folders: list[dict]) -> dict`：`{"folder","model","desktop","why"}`；`folder` 必须在给定列表内，`model` 是 `haiku|sonnet|opus|fable`；没有合适文件夹时 `folder` 为 None。校验不过抛错。
- `trouble(task: dict, error: str) -> dict`：`{"action":"retry"|"give_up"|"escalate","why"}`。
- `patrol(events: list[dict], beats: dict) -> list[str]`：巡检，返回要告诉主人的话，没事返回空列表。盯互相 @ 的异常：重复派同一件事、两边互等、长时间没回音。
- `ok() -> bool`。

### `hub/lease.py`、`hub/super.py`、`prompts/super.md`（A9）
- `class Lease(me, order: list[str], heartbeat_sec, stepdown_sec, takeover_sec, now)`：纯逻辑，不碰网络，时间由 `now()` 注入。
  - `seen(from_, is_super, super_ok)`：收到一条心跳，含自己的回声。`tick() -> "become" | "step_down" | None`。`is_super`、`current() -> str | None`、`offline() -> list[str]`。
  - 规则：启动或断线恢复后先静听 `takeover_sec`；现任掉线超过 `takeover_sec` 或报告 `super_ok=false`，按顺序错开接任，第 n 位多等 n 个 `heartbeat_sec`；自己 `stepdown_sec` 听不到自己的回声就停职；看到别人也是 super 时，接任顺序靠后的退位；原主回来不抢回。
- `class Super(cfg, roster, store)`：一个 `Resident`。`handle(kind: str, text: str) -> str`；`ok()`。没有派活能力。

### `hub/cli.py`（A2）、`hub/main.py`（A0）
命令行只做两件事：直接改 `folders.json`；或往 `requests` 表写一行、等后台程序写回 `reply`（JSON，`{"ok":bool,"text":str,...}`）。
- `hub send --to 名字 [--msg 编号 ...] [--file 路径 ...] [--sure]`：会话编号取环境变量 `CLAUDE_CODE_SESSION_ID`，没有就报错。退出码 0 已发出、1 失败、3 拿不准（要 info 问人，人确认后加 `--sure` 并用 `--msg` 指原来那句）。
- `hub said`、`hub status`、`hub tasks`、`hub folders [open|close|auto] ...`。
- `hub wait`：阻塞到有新话要说，打印后退出并标记已说。给 info 放在后台用，退出即唤醒 info。
- `requests.op`：`send`，`args` = `{"session_id","to","msg_ids","files","sure"}`。

### `skill/SKILL.md`、`prompts/info.md`（A2）
装到 `~/.claude/skills/claude-hub/`。加载后先做初始化：说明当前工作文件夹会对别人开放、其他都不开放，问人要不要增减，得到答复再运行 `hub folders open`；然后挂上 `hub wait`。

### `install.sh`、`doctor.py`、`server/`（A1）
- `server/setup.sh`：在服务器上建 ntfy 账号和频道权限，幂等，不动别的服务和已有账号。**由 A0 运行，别人只写不跑。**
- `install.sh`：把程序装到 `~/.local/share/claude-hub`，建数据目录、钥匙、配置，挂 launchd，装 skill 和 `hub` 命令。支持 `--uninstall`。缺什么就报错停下。
- `doctor.py`：逐项自检，一行一项。

## 主循环对各模块的补充约定（A0，2026-12-26）

- `Admin`、`Super` 都有 `start()` / `stop()`；`ok()` 没启动时返回 False。
- `run.work` 的 task 比台账行多 `files`（附件绝对路径列表）和 `out_dir`（要交回的文件放这里）。两者都在 `开放文件夹/.claude-hub/<任务前8位>/` 下。
- `Super.handle` 的 kind：`offline`、`escalate`；没必要说就返回空字符串。
- 命令行另有 `hub again <任务编号>`：审批超时的任务重新请求审批，`op=again`。
- 回复字典的 `code` 就是退出码。后台程序每 2 秒更新 kv 的 `alive`，命令行据此判断它在不在。
- 同一句人话对同一个人只能派一次，上次没做成（failed）的可以再派；`--sure` 要求人在那句话之后又说过话。这两条在主循环里拦，不靠提示词。
- 审批批的是「这件事 + 这个文件夹」，重试换了文件夹要重新批。
