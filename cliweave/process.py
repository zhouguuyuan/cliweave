"""Single execution, terminal result parsing, and owned process group cleanup for official headless CLIs.

Run only caller-supplied argv/env: do not read credentials or configuration directories, append permission flags, switch models, or replay.
Start with start_new_session=True; clean up only the process group created by this call (pgid == leader pid).
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time

__all__ = ["run_cli", "parse_cli_result", "group_exists", "signal_group"]

_TERM_GRACE = 5.0       # Maximum wait for leader exit and stderr collection after timeout/cancellation
_DESCENDANT_GRACE = 0.3  # Delay between SIGTERM and SIGKILL for descendants remaining after normal exit
_KILL_WAIT = 1.0        # Maximum wait to confirm group disappearance after SIGKILL
_REMAINED = "Owned descendants remained after CLI exit; cleanup attempted, not counted as success"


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
    """Probe only the group created by this start_new_session; do not claim cleanup when unconfirmed."""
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
        raise NotImplementedError("unsupported_platform: POSIX process groups are unavailable on this platform")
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
    """After reaping the leader, handle remaining group members with TERM, a bounded wait, then KILL."""
    signal_group(pid, signal.SIGTERM)
    if not _wait_group_gone(pid, grace):
        signal_group(pid, signal.SIGKILL)
        _wait_group_gone(pid, _KILL_WAIT)


def run_cli(prompt: str, cwd: str, timeout: float, argv: list[str], env: dict,
            channel: str, *, result_parser=None) -> tuple[dict, int, str]:
    """Execute the official CLI once with JSON output; return (payload, exit_code, diagnostic)."""
    if os.name != "posix" or not hasattr(os, "killpg"):
        return _failure("unsupported_platform", "This platform does not support owned process group cleanup; task not started", 2)
    started = time.monotonic()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=cwd, env=env,
                                start_new_session=True)
    except OSError:
        return _failure("cli_unavailable", "Cannot start official CLI")
    try:
        stdout, stderr = proc.communicate(prompt.encode(), timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        # Include descendants left by an exited leader; operate only on the process group owned by this call.
        stderr = _stop_after_interrupt(proc)
        cancelled = isinstance(exc, KeyboardInterrupt)
        return _failure("cancelled" if cancelled else "timeout",
                        "Task stopped; no automatic replay", 130 if cancelled else 124,
                        stderr.decode(errors="replace"), native_exit_code=proc.returncode)
    diagnostic = stderr.decode(errors="replace")
    descendants_at_exit = group_exists(proc.pid)
    if descendants_at_exit:
        # EOF proves only output closure; normal exit still requires owned group cleanup and does not prove task success.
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
            # A process outside this group holds the pipe: stop waiting for EOF without touching processes not owned by this call.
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
            raise ValueError("Result is not a JSON object")
    except (ValueError, UnicodeDecodeError):
        return _failure(
            "process_group_remained" if descendants_at_exit else "invalid_result",
            _REMAINED if descendants_at_exit else "Official CLI did not return a valid terminal JSON result", 1, diagnostic,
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
            else "Official CLI exit status, permissions, or terminal result did not satisfy the success contract",
        }
    return result, 0 if valid else 1, diagnostic
