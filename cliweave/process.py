"""官方无头 CLI 的单次执行、终态解析与自有进程组清理。

只运行调用方给出的 argv/env：不读取凭据或配置目录、不追加权限参数、不换模型、不重放。
进程以 start_new_session=True 启动，清理只针对本调用创建的进程组（pgid == 组长 pid）。
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time

__all__ = ["run_cli", "parse_cli_result", "group_exists", "signal_group"]

_TERM_GRACE = 5.0       # 超时/取消后等待组长退出并收齐 stderr 的上限
_DESCENDANT_GRACE = 0.3  # 正常退出后残留后代 SIGTERM 到 SIGKILL 的间隔
_KILL_WAIT = 1.0        # SIGKILL 后确认组消失的上限
_REMAINED = "CLI 退出后仍有本次同组后代；已尝试回收，不计成功"


def _failure(code: str, message: str, exit_code: int = 1, diagnostic: str = "", *,
             native_exit_code: int | None = None,
             descendants_at_exit: bool | None = None) -> tuple[dict, int, str]:
    payload = {"status": "error", "error": {"code": code, "message": message}}
    if native_exit_code is not None:
        payload.update(native_exit_code=native_exit_code, exit_code=native_exit_code)
    if descendants_at_exit is not None:
        payload["descendants_at_exit"] = descendants_at_exit
    return payload, exit_code, diagnostic


def group_exists(pid: int) -> bool:
    """只探测本次 start_new_session 创建的组；无法确认时不声称已清理。"""
    if not hasattr(os, "killpg"):
        return True
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def signal_group(pid: int, sig: int) -> None:
    if not hasattr(os, "killpg"):
        raise NotImplementedError("unsupported_platform: 当前平台无 POSIX 进程组")
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass


def _wait_group_gone(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while group_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    return not group_exists(pid)


def _kill_remaining(pid: int, grace: float) -> None:
    """组长已回收后处理同组残留：先 TERM，有界等待后 KILL。"""
    signal_group(pid, signal.SIGTERM)
    if not _wait_group_gone(pid, grace):
        signal_group(pid, signal.SIGKILL)
        _wait_group_gone(pid, _KILL_WAIT)


def run_cli(prompt: str, cwd: str, timeout: float, argv: list[str], env: dict,
            channel: str, *, result_parser=None) -> tuple[dict, int, str]:
    """执行一次官方 CLI（JSON 输出），返回 (payload, exit_code, diagnostic)。"""
    if os.name != "posix" or not hasattr(os, "killpg"):
        return _failure("unsupported_platform", "当前平台不支持自有进程组清理；未启动任务", 2)
    started = time.monotonic()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=cwd, env=env,
                                start_new_session=True)
    except OSError:
        return _failure("cli_unavailable", "无法启动官方 CLI")
    try:
        stdout, stderr = proc.communicate(prompt.encode(), timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        # 包含已经退出的组长留下的后代；仅操作本调用拥有的进程组。
        stderr = _stop_after_interrupt(proc)
        cancelled = isinstance(exc, KeyboardInterrupt)
        return _failure("cancelled" if cancelled else "timeout",
                        "任务已停止；不会自动重放", 130 if cancelled else 124,
                        stderr.decode(errors="replace"), native_exit_code=proc.returncode)
    diagnostic = stderr.decode(errors="replace")
    descendants_at_exit = group_exists(proc.pid)
    if descendants_at_exit:
        # EOF 只证明输出已关闭；正常退出也必须回收本次自有组，不算任务成功。
        _kill_remaining(proc.pid, _DESCENDANT_GRACE)
    parser = result_parser or parse_cli_result
    return parser(stdout, diagnostic, proc.returncode, descendants_at_exit, channel, started)


def _stop_after_interrupt(proc: subprocess.Popen) -> bytes:
    signal_group(proc.pid, signal.SIGTERM)
    try:
        _, stderr = proc.communicate(timeout=_TERM_GRACE)
    except subprocess.TimeoutExpired:
        signal_group(proc.pid, signal.SIGKILL)
        try:
            _, stderr = proc.communicate(timeout=_TERM_GRACE)
        except subprocess.TimeoutExpired:
            # 管道被已脱离本组的进程持有：不再等待 EOF，也不去碰不属于本调用的进程。
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe:
                    pipe.close()
            proc.wait(timeout=_TERM_GRACE)
            stderr = b""
    signal_group(proc.pid, signal.SIGKILL)
    _wait_group_gone(proc.pid, _KILL_WAIT)
    return stderr or b""


def parse_cli_result(stdout: bytes, diagnostic: str, returncode: int, descendants_at_exit: bool,
                  channel: str, started: float) -> tuple[dict, int, str]:
    try:
        payload = json.loads(stdout)
        if not isinstance(payload, dict):
            raise ValueError("结果不是 JSON 对象")
    except (ValueError, UnicodeDecodeError):
        return _failure(
            "process_group_remained" if descendants_at_exit else "invalid_result",
            _REMAINED if descendants_at_exit else "官方 CLI 未返回有效 JSON 终态", 1, diagnostic,
            native_exit_code=returncode, descendants_at_exit=descendants_at_exit,
        )
    response = payload.get("result")
    valid = (not descendants_at_exit and returncode == 0 and payload.get("is_error") is False
             and payload.get("subtype") == "success" and isinstance(response, str)
             and bool(response.strip()) and not payload.get("permission_denials"))
    result = {
        "status": "success" if valid else "error", "channel": channel,
        "native_cli": "claude", "execution_method": "headless_cli", "native_exit_code": returncode,
        "exit_code": returncode, "subtype": payload.get("subtype"),
        "is_error": payload.get("is_error"), "response": response if isinstance(response, str) else None,
        "session_id": payload.get("session_id"), "permission_denials": payload.get("permission_denials"),
        "usage": payload.get("usage"), "served_model": None, "selected_account": None,
        "duration_seconds": round(time.monotonic() - started, 4),
        "descendants_at_exit": descendants_at_exit,
    }
    if not valid:
        error_code = ("permission_denied" if payload.get("permission_denials")
                      else "process_group_remained" if descendants_at_exit
                      else "native_agent_failed")
        result["error"] = {
            "code": error_code,
            "message": _REMAINED if descendants_at_exit
            else "官方 CLI 退出状态、权限或终态未满足成功契约",
        }
    return result, 0 if valid else 1, diagnostic
