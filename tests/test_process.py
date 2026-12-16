"""Synthetic CLI regressions for cliweave.process; run only local temporary Python scripts, not real upstreams."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import sys
import time

import pytest

from cliweave import process

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Inspect /proc state owned by this test")

_SUCCESS = {"result": "local artifact", "subtype": "success", "is_error": False,
            "permission_denials": [], "session_id": "s-1", "usage": {"input_tokens": 4}}


def _running(pid: int) -> bool:
    try:
        body = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return body[body.rfind(")") + 2:].split()[0] != "Z"


@pytest.fixture
def owned(monkeypatch):
    """Track leaders started by this test and clean up owned groups at teardown."""
    procs = []
    original = process.subprocess.Popen

    def capture(*args, **kwargs):
        proc = original(*args, **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(process.subprocess, "Popen", capture)
    yield procs
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)


def _script(tmp_path: Path, body: str) -> list[str]:
    path = tmp_path / "synthetic_cli.py"
    path.write_text("import json, sys, time, subprocess, pathlib\nsys.stdin.read()\n" + body)
    return [sys.executable, "-I", str(path)]


def _run(tmp_path, argv, timeout=10):
    return process.run_cli("local fixture", str(tmp_path), timeout, argv, dict(os.environ), "test")


def _emit(payload, code=0) -> str:
    return f"print({json.dumps(payload)!r})\nsys.exit({code})\n"


def test_valid_json_success(tmp_path, owned):
    payload, code, _ = _run(tmp_path, _script(tmp_path, _emit(_SUCCESS)))
    assert code == 0 and payload["status"] == "success"
    assert payload["response"] == "local artifact" and payload["channel"] == "test"
    assert payload["native_exit_code"] == 0 and payload["descendants_at_exit"] is False
    assert payload["session_id"] == "s-1" and payload["usage"] == {"input_tokens": 4}
    assert payload["subtype"] == "success" and payload["is_error"] is False
    assert payload["served_model"] is None and payload["selected_account"] is None
    assert isinstance(payload["duration_seconds"], float) and "error" not in payload


def test_prompt_is_sent_on_stdin(tmp_path, owned):
    path = tmp_path / "echo_cli.py"
    path.write_text("import json, sys\nprint(json.dumps({'result': sys.stdin.read(), 'subtype': 'success',"
                    " 'is_error': False, 'permission_denials': []}))\n")
    payload, code, _ = _run(tmp_path, [sys.executable, "-I", str(path)])
    assert code == 0 and payload["response"] == "local fixture"


def test_permission_denied(tmp_path, owned):
    denied = {**_SUCCESS, "permission_denials": [{"tool_name": "Read"}]}
    payload, code, _ = _run(tmp_path, _script(tmp_path, _emit(denied)))
    assert code == 1 and payload["error"]["code"] == "permission_denied"
    assert payload["permission_denials"] == [{"tool_name": "Read"}]
    assert payload["native_exit_code"] == 0


@pytest.mark.parametrize("stdout", ["not valid JSON", "", json.dumps(["not an object"])])
def test_invalid_or_empty_output(tmp_path, owned, stdout):
    body = f"sys.stdout.write({stdout!r})\nsys.stderr.write('diag')\n"
    payload, code, diagnostic = _run(tmp_path, _script(tmp_path, body))
    assert code == 1 and payload["status"] == "error"
    assert payload["error"]["code"] == "invalid_result"
    assert payload["native_exit_code"] == 0 and payload["descendants_at_exit"] is False
    assert diagnostic == "diag"


def test_empty_response_is_not_success(tmp_path, owned):
    payload, code, _ = _run(tmp_path, _script(tmp_path, _emit({**_SUCCESS, "result": "  "})))
    assert code == 1 and payload["error"]["code"] == "native_agent_failed"
    assert payload["response"] == "  "


def test_nonzero_exit_preserves_native_code(tmp_path, owned):
    failed = {**_SUCCESS, "is_error": True, "subtype": "error_during_execution"}
    payload, code, _ = _run(tmp_path, _script(tmp_path, _emit(failed, 3)))
    assert code == 1 and payload["error"]["code"] == "native_agent_failed"
    assert payload["native_exit_code"] == 3 and payload["exit_code"] == 3
    assert payload["is_error"] is True and payload["subtype"] == "error_during_execution"


def test_nonzero_exit_with_success_terminal_still_fails(tmp_path, owned):
    payload, code, _ = _run(tmp_path, _script(tmp_path, _emit(_SUCCESS, 2)))
    assert code == 1 and payload["status"] == "error" and payload["native_exit_code"] == 2


def test_missing_cli_is_unavailable(tmp_path, owned):
    payload, code, _ = _run(tmp_path, [str(tmp_path / "does-not-exist")])
    assert code == 1 and payload == {"status": "error", "error": {
        "code": "cli_unavailable", "message": "Cannot start official CLI"}}


def _child_script(tmp_path: Path) -> None:
    (tmp_path / "child.py").write_text('''import os,pathlib,signal,time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path('child.ready').write_text(str(os.getpid()))
time.sleep(60)
''')


_SPAWN_CHILD = '''subprocess.Popen([sys.executable, '-I', 'child.py'], stdin=subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
deadline = time.monotonic() + 5
while not pathlib.Path('child.ready').exists():
    if time.monotonic() > deadline:
        raise RuntimeError('child did not start')
    time.sleep(0.01)
'''


def _assert_reaped(pid: int) -> None:
    deadline = time.monotonic() + 2
    while _running(pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not _running(pid), "Descendants owned by this call are still running"


@pytest.mark.parametrize("stdout,error", [
    (json.dumps(_SUCCESS), "process_group_remained"),
    ("not valid JSON", "process_group_remained"),
    (json.dumps({**_SUCCESS, "permission_denials": [{"tool_name": "Read"}]}), "permission_denied"),
])
def test_normal_exit_reaps_owned_descendants(tmp_path, owned, stdout, error):
    _child_script(tmp_path)
    payload, code, _ = _run(tmp_path, _script(tmp_path, _SPAWN_CHILD + f"print({stdout!r})\n"))
    pid = int((tmp_path / "child.ready").read_text())
    assert code == 1, "Leader exit zero must not conceal owned background descendants"
    assert payload["status"] == "error" and payload["error"]["code"] == error
    assert payload["native_exit_code"] == 0 and payload["descendants_at_exit"] is True
    _assert_reaped(pid)
    assert not process.group_exists(owned[0].pid)


def test_timeout_cleans_owned_group(tmp_path, owned):
    _child_script(tmp_path)
    payload, code, _ = _run(tmp_path, _script(tmp_path, _SPAWN_CHILD + "time.sleep(60)\n"), timeout=1)
    pid = int((tmp_path / "child.ready").read_text())
    assert code == 124 and payload["error"]["code"] == "timeout"
    assert payload["native_exit_code"] == -signal.SIGTERM
    assert "descendants_at_exit" not in payload, "An abnormally returned process must not fabricate normal-exit observations"
    _assert_reaped(pid)
    assert not process.group_exists(owned[0].pid)


def test_timeout_escalates_when_leader_ignores_term(tmp_path, owned, monkeypatch):
    monkeypatch.setattr(process, "_TERM_GRACE", 0.5)
    body = "import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)\n"
    path = tmp_path / "stubborn.py"
    path.write_text("import sys, time\n" + body)
    payload, code, _ = _run(tmp_path, [sys.executable, "-I", str(path)], timeout=0.5)
    assert code == 124 and payload["native_exit_code"] == -signal.SIGKILL
    assert not process.group_exists(owned[0].pid)


def test_cleanup_does_not_touch_unrelated_process(tmp_path, owned):
    import subprocess
    bystander = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"],
                                 start_new_session=True)
    try:
        _child_script(tmp_path)
        _run(tmp_path, _script(tmp_path, _SPAWN_CHILD + "time.sleep(60)\n"), timeout=1)
        assert bystander.poll() is None, "Cleanup crossed into a process group not owned by this call"
    finally:
        bystander.kill()
        bystander.wait(timeout=5)


def test_unsupported_platform_does_not_spawn(tmp_path, owned, monkeypatch):
    monkeypatch.delattr(process.os, "killpg")
    payload, code, _ = _run(tmp_path, _script(tmp_path, _emit(_SUCCESS)))
    assert code == 2 and payload["error"]["code"] == "unsupported_platform"
    assert owned == []
    assert process.group_exists(12345) is True, "Do not claim cleanup when unconfirmed"
    with pytest.raises(NotImplementedError):
        process.signal_group(12345, signal.SIGTERM)


def test_group_helpers_on_missing_group():
    assert process.group_exists(2 ** 22 + 12345) is False
    process.signal_group(2 ** 22 + 12345, signal.SIGTERM)
