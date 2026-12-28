"""审批关口：跑配置里的审批命令，把退出码翻译成结果。约定见 docs/protocol.md。"""
import json
import os
import signal
import subprocess

from . import core

GRACE = 60  # 命令自己负责按时超时，这是留给它收尾的宽限（秒）；批折子单次网络请求最长 30 秒
RESULTS = {0: "approved", 1: "rejected", 2: "timeout"}


def ask(task: dict, folder: str, model: str, timeout: int) -> str:
    cmd = core.load_config()["approval_cmd"]
    data = json.dumps({"id": task["id"], "from": task["peer"], "text": task["text"],
                       "folder": folder, "model": model, "timeout": timeout}, ensure_ascii=False) + "\n"
    try:
        # 单独成组，超时时才能连孙进程一起杀掉
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                             start_new_session=True)
    except (OSError, IndexError) as e:
        raise core.HubError(f"请求审批：启动审批命令 {cmd} 失败（{e}），期望 approval_cmd 是可执行的命令")
    try:
        _, err = p.communicate(data.encode(), timeout=timeout + GRACE)
    except subprocess.TimeoutExpired:
        raise core.HubError(f"请求审批：审批命令 {cmd} 过了 {timeout + GRACE} 秒还没退出，已杀掉；期望它在 {timeout} 秒内按超时退出")
    finally:
        # 超时或被打断时都不能留下还在等人点的进程
        if p.returncode is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.communicate()
    if p.returncode not in RESULTS:
        tail = err.decode(errors="replace")[-500:]
        raise core.HubError(f"请求审批：审批命令退出码 {p.returncode}，期望 0/1/2；stderr 末尾：{tail}")
    return RESULTS[p.returncode]
