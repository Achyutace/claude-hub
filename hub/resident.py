"""常驻对话：一个一直活着的 claude 进程，往标准输入追加一条消息就是唤醒一次，空闲时不花钱。

进程死了、连续两次超时、轮数到上限，都换一个新对话，并把使用方给的近期台账（handover）喂给它。
换不起来就抛 HubError，绝不假装有回答。
"""
import json
import os
import queue
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import core
from .core import HubError

TOOLS = "Read,Grep,Glob"                                        # 只读；不给 Bash，不给写
START_GRACE_SEC = 1.0      # 启动后观察这么久，立刻退出的算起不来
STOP_GRACE_SEC = 5.0
HANDOVER_TIMEOUT_SEC = 180
TIMEOUTS_BEFORE_RENEW = 2
WATCH_SEC = 2.0            # 看门线程多久看一眼
REVIVE_RETRY_SEC = 30.0    # 救不活时隔多久再试


class Resident:
    def __init__(self, name, model, system_prompt, cwd, allow_read, max_turns, *, claude_bin="claude", handover=None):
        if max_turns < 1:
            raise HubError(f"常驻对话 {name}：轮数上限应为正整数，实际是 {max_turns}")
        self.name, self.model, self.system_prompt = name, model, system_prompt
        self.cwd = Path(cwd)
        self.allow_read = [str(p) for p in allow_read]
        self.max_turns = max_turns
        self.claude_bin = claude_bin
        self.handover = handover
        self.generation = 0            # 第几代对话，换一次加一
        self._lock = threading.RLock() # 串行：同一时刻只有一个问题在等回答
        self._proc = None
        self._q = queue.Queue()        # (代数, 一行输出)；一行为 None = 该代进程的输出结束
        self._turns = 0                # 本代已经问过几轮
        self._stale = 0                # 本代里超时作废、但回答还可能迟到的轮数
        self._timeouts = 0             # 连续超时次数
        self._cost_past = 0.0          # 前几代一共花的钱
        self._cost_now = 0.0           # 本代累计（claude 报的就是累计值）
        self._noise = []               # 最近几行非 JSON 输出，报错时带上
        self._started = False
        self._watcher = None
        self._new_prompt = False

    def _watch(self) -> None:
        """看门：空闲时进程死了没人问它，就永远没人发现。这里发现了就换新对话；救不活就大声记日志，过一会儿再试。"""
        wait = WATCH_SEC
        while self._started:
            time.sleep(wait)
            wait = WATCH_SEC
            if not self._started or not self._lock.acquire(blocking=False):
                continue  # 有人正在问，那边自己会处理
            try:
                if self._started and (self._proc is None or self._proc.poll() is not None):
                    try:
                        self._renew("看门线程发现进程不在了")
                    except HubError as e:
                        core.log(self.name, f"!!! 常驻对话救不活，{REVIVE_RETRY_SEC:.0f} 秒后再试：{e}")
                        wait = REVIVE_RETRY_SEC
            finally:
                self._lock.release()

    # ---------- 进程 ----------
    def _command(self) -> list:
        settings = {"permissions": {
            "allow": [f"Read(//{p.lstrip('/')}/**)" for p in self.allow_read],
            "deny": [f"Read(//{str(core.HOME).lstrip('/')}/keys/**)", f"Read(//{str(core.HOME).lstrip('/')}/token)"]}}
        return [self.claude_bin, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--model", self.model, "--strict-mcp-config", "--setting-sources", "project", "--tools", TOOLS,
                "--permission-mode", "dontAsk", "--settings", json.dumps(settings, ensure_ascii=False),
                "--system-prompt", self.system_prompt]

    def set_prompt(self, text: str) -> None:
        """换说明。正在跑的对话用的还是旧的，所以下次问之前换一个新对话。"""
        if text != self.system_prompt:
            self.system_prompt, self._new_prompt = text, True

    def _spawn(self) -> None:
        if not self.cwd.is_dir():
            raise HubError(f"启动常驻对话 {self.name}：工作目录 {self.cwd} 不存在")
        env = core.claude_env()
        self.generation += 1
        self._turns = self._stale = self._timeouts = 0
        self._noise = []
        self._new_prompt = False
        try:
            proc = subprocess.Popen(self._command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                    cwd=str(self.cwd), env=env, start_new_session=True)
        except OSError as e:
            raise HubError(f"启动常驻对话 {self.name}：运行 {self.claude_bin} 失败（{e}）")
        self._proc = proc
        threading.Thread(target=self._pump, args=(proc, self.generation), daemon=True,
                         name=f"resident-{self.name}-{self.generation}").start()
        deadline = time.time() + START_GRACE_SEC
        while time.time() < deadline:
            if proc.poll() is not None:
                time.sleep(0.1)  # 让读线程把遗言收完
                self._drain_noise()
                self._proc = None
                for pipe in (proc.stdin, proc.stdout):
                    try:
                        pipe.close()
                    except OSError:
                        pass
                raise HubError(f"启动常驻对话 {self.name}：进程刚启动就退出了（退出码 {proc.returncode}），"
                               f"最后的输出：{self._last_words()}")
            time.sleep(0.05)
        core.log(self.name, f"第 {self.generation} 代对话已启动，pid {proc.pid}，模型 {self.model}")

    def _pump(self, proc, gen) -> None:
        try:
            for line in proc.stdout:
                self._q.put((gen, line))
        except ValueError:  # 管道在别处被关掉
            pass
        self._q.put((gen, None))

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        self._cost_past += self._cost_now
        self._cost_now = 0.0
        try:
            proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # 自己起的进程组，连带它起的子进程一起杀
            except (ProcessLookupError, PermissionError):  # 已经退出（macOS 对僵尸进程组报无权限）
                pass
        try:
            proc.wait(timeout=STOP_GRACE_SEC)
        except subprocess.TimeoutExpired:
            raise HubError(f"停下常驻对话 {self.name}：pid {proc.pid} 杀不掉")
        try:
            proc.stdout.close()
        except OSError:
            pass

    def _renew(self, why: str) -> None:
        """换一个新对话，并喂近期台账。失败抛 HubError。"""
        core.log(self.name, f"换新对话：{why}")
        self._kill()
        try:
            self._spawn()
            if self.handover is not None:
                self._turn(self.handover(), HANDOVER_TIMEOUT_SEC)
        except (HubError, _Dead, _Timeout) as e:
            self._kill()
            raise HubError(f"常驻对话 {self.name} 换代失败（起因：{why}）：{e}")

    # ---------- 一轮 ----------
    def _note(self, line: str) -> None:
        self._noise = (self._noise + [line.strip()[:300]])[-5:]

    def _last_words(self) -> str:
        return " | ".join(self._noise) if self._noise else "（没有输出）"

    def _drain_noise(self) -> None:
        while True:
            try:
                gen, line = self._q.get_nowait()
            except queue.Empty:
                return
            if gen == self.generation and line:
                self._note(line)

    def _turn(self, text: str, timeout: float) -> str:
        """发一条、等这一条的回答。进程死了抛 _Dead，超时抛 _Timeout。"""
        proc, gen = self._proc, self.generation
        msg = json.dumps({"type": "user", "message": {"role": "user", "content": text}}, ensure_ascii=False)
        try:
            proc.stdin.write(msg + "\n")
            proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise _Dead(f"写不进标准输入（{e}）")
        self._turns += 1
        deadline = time.time() + timeout
        while True:
            left = deadline - time.time()
            if left <= 0:
                self._stale += 1
                raise _Timeout(f"{timeout} 秒内没有回答")
            try:
                g, line = self._q.get(timeout=left)
            except queue.Empty:
                continue
            if g != gen:
                continue  # 上一代的残留
            if line is None:
                raise _Dead(f"进程退出了（退出码 {proc.poll()}），最后的输出：{self._last_words()}")
            try:
                d = json.loads(line)
            except ValueError:
                if line.strip():
                    self._note(line)
                    core.log(self.name, f"收到一行不是 JSON 的输出，已跳过：{line.strip()[:200]}")
                continue
            if not isinstance(d, dict) or d.get("type") != "result":
                continue
            if isinstance(d.get("total_cost_usd"), (int, float)):
                self._cost_now = float(d["total_cost_usd"])
            if self._stale:
                self._stale -= 1  # 这是之前超时那一轮迟到的回答，不是这一轮的
                continue
            if d.get("is_error") or not isinstance(d.get("result"), str):
                raise HubError(f"常驻对话 {self.name}：这一轮报错（{d.get('subtype')}）：{str(d.get('result'))[:300]}")
            return d["result"]

    # ---------- 对外 ----------
    def start(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                raise HubError(f"启动常驻对话 {self.name}：已经在运行（pid {self._proc.pid}）")
            self._proc = None
            self._spawn()
            self._started = True
            self._watcher = threading.Thread(target=self._watch, daemon=True, name=f"resident-{self.name}-watch")
            self._watcher.start()

    def stop(self) -> None:
        self._started = False       # 先立旗：正在等回答的那一轮看到进程没了，不会去换代
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):  # 已经退出（macOS 对僵尸进程组报无权限）
                pass
        with self._lock:
            self._kill()

    def alive(self) -> bool:
        proc = self._proc
        return self._started and proc is not None and proc.poll() is None

    def cost(self) -> float:
        return self._cost_past + self._cost_now

    def ask(self, text: str, timeout: float = 180) -> str:
        with self._lock:
            if not self._started:
                raise HubError(f"问常驻对话 {self.name}：还没启动，先调 start()")
            if self._proc is None or self._proc.poll() is not None:
                self._renew("进程不在了")
            elif self._turns >= self.max_turns:
                self._renew(f"已满 {self.max_turns} 轮")
            elif self._new_prompt:
                self._renew("名册变了")
            elif self._timeouts >= TIMEOUTS_BEFORE_RENEW:
                self._renew(f"连续 {self._timeouts} 次超时")
            try:
                answer = self._turn(text, timeout)
            except _Dead as e:
                if not self._started:
                    raise HubError(f"问常驻对话 {self.name}：对话已被停下")
                # 问到一半死了：换新对话，同一个问题再问一次；再死就报错
                self._renew(f"问到一半进程死了：{e}")
                try:
                    answer = self._turn(text, timeout)
                except _Dead as e2:
                    self._kill()
                    raise HubError(f"问常驻对话 {self.name}：换了新对话后进程又死了：{e2}")
                except _Timeout as e2:
                    self._timeouts += 1
                    raise HubError(f"问常驻对话 {self.name}：换了新对话后{e2}")
            except _Timeout as e:
                self._timeouts += 1
                raise HubError(f"问常驻对话 {self.name}：{e}（连续第 {self._timeouts} 次，"
                               f"满 {TIMEOUTS_BEFORE_RENEW} 次下回换新对话）")
            self._timeouts = 0
            return answer

    def ask_json(self, text: str, keys: set, timeout: float = 180) -> dict:
        with self._lock:
            answer = self.ask(text, timeout)
            try:
                return parse_json(answer, keys)
            except ValueError as e:
                core.log(self.name, f"回答格式不对（{e}），追问一次")
                again = self.ask(f"【格式】你上一条回答格式不对：{e}。请对上一条消息重新作答，"
                                 f"只输出一行 JSON 对象，必须包含这些键：{sorted(keys)}，不要代码块，不要别的字。", timeout)
                try:
                    return parse_json(again, keys)
                except ValueError as e2:
                    raise HubError(f"问常驻对话 {self.name}：追问一次后回答仍不是要的 JSON（{e2}），"
                                   f"期望含键 {sorted(keys)}，实际回答：{again[:300]}")


class _Dead(Exception):
    pass


class _Timeout(Exception):
    pass


def parse_json(answer: str, keys: set) -> dict:
    """从回答里取出 JSON 对象。容忍代码块围栏和前后多余的字；取不出或缺键抛 ValueError。"""
    s = answer.strip()
    if s.startswith("```"):
        s = s.strip("`").strip()
        if s[:4].lower() == "json":
            s = s[4:]
    try:
        d = json.loads(s)
    except ValueError:
        a, b = s.find("{"), s.rfind("}")
        if a < 0 or b <= a:
            raise ValueError("回答里没有 JSON 对象")
        try:
            d = json.loads(s[a:b + 1])
        except ValueError as e:
            raise ValueError(f"不是合法 JSON（{e}）")
    if not isinstance(d, dict):
        raise ValueError(f"应为 JSON 对象，实际是 {type(d).__name__}")
    lack = sorted(set(keys) - set(d))
    if lack:
        raise ValueError(f"缺少键 {lack}")
    return d
