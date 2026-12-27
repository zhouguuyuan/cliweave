"""Synthetic native output: locate failure branches safely; success requires actual process exit."""
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from cliweave.bridge import ClaudeBridgeSession


@pytest.mark.parametrize("raw,stage,exception", [
    (b"private-secret invalid json\n", "non_json", "JSONDecodeError"),
    (b"\xff\n", "non_json", "UnicodeDecodeError"),
    (b"[]\n", "event_shape", "TypeError"),
    ({"type": "assistant", "parent_tool_use_id": "private-secret"}, "parent_tool", "ValueError"),
    ({"type": "stream_event", "event": None}, "stream_event", "TypeError"),
    ({"type": "stream_event", "event": {"type": "message_start", "message": []}}, "stream_event", "TypeError"),
    ({"type": "stream_event", "event": {"type": "content_block_delta", "delta": None}}, "stream_event", "TypeError"),
    ({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": {"private-secret": 1}}}}, "stream_event", "TypeError"),
    ({"type": "assistant", "message": []}, "assistant_message", "TypeError"),
    ({"type": "assistant", "message": {"content": ["private-secret"]}}, "assistant_message", "TypeError"),
    ({"type": "assistant", "message": {"content": [{"type": "text", "text": []}]}}, "assistant_message", "TypeError"),
    ({"type": "assistant", "error": {"private-secret": 1}}, "assistant_message", "TypeError"),
    ({"type": "user", "message": []}, "user_message", "TypeError"),
    ({"type": "rate_limit_event", "rate_limit_info": []}, "rate_limit_info", "TypeError"),
    (b'x' * 300 + b'\n', "line_limit", "ValueError"),
])
def test_bad_event_has_private_safe_branch_diagnostics(raw, stage, exception, caplog):
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"))
        reader = asyncio.StreamReader(limit=256)
        reader.feed_data(raw if isinstance(raw, bytes) else json.dumps(raw).encode() + b"\n")
        reader.feed_eof()
        session.process = SimpleNamespace(stdout=reader)
        session._waiters = {"private-secret": None}
        await session._pump()
        failure = session._queue.get_nowait()
        assert failure["type"] == "error" and failure["error"]["code"] == "native_protocol_error"
        assert failure["error"]["diagnostic_stage"] == stage
        assert failure["error"]["exception_type"] == exception
        assert not failure.get("safe_fallback") and session._queue.empty()
        assert "private-secret" not in json.dumps(failure) + caplog.text
        assert f"diagnostic_stage={stage}" in caplog.text
        assert f"exception_type={exception}" in caplog.text
    asyncio.run(run())


RESULT = {"type": "result", "subtype": "success", "is_error": False, "usage": {"input_tokens": 7, "output_tokens": 3}}


@pytest.mark.parametrize("tail", [
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "private-secret"}]}},
    {"type": "user", "message": {"content": []}},
    {"type": "stream_event", "event": {}},
    RESULT,
    {"type": "system", "subtype": "permission_denied"},
])
def test_new_turn_after_result_is_not_silently_discarded(tail):
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"))
        reader = asyncio.StreamReader()
        reader.feed_data((json.dumps(RESULT) + "\n" + json.dumps(tail) + "\n").encode())
        reader.feed_eof()
        session.process = SimpleNamespace(stdout=reader)
        await session._pump()
        failure = session._queue.get_nowait()
        assert failure["error"]["diagnostic_stage"] == "post_result_event"
        assert not failure.get("safe_fallback") and session._queue.empty()
        assert "private-secret" not in json.dumps(failure)
    asyncio.run(run())


def test_cancel_drains_paused_pipe_without_waiting_for_text_credit():
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"))
        proc = session.process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", 'import os; os.write(1, b"x" * 524288)',
            stdout=asyncio.subprocess.PIPE, limit=4096, start_new_session=True)
        # Leave the pipe paused and the producer blocked with no HTTP consumer.
        await asyncio.wait_for(proc.stdout.readexactly(1), 2)
        for _ in range(128):
            await session._queue.text("x" * session._queue.MAX_CHARS)
        session._spawn(session._queue.text("blocked"))
        await asyncio.sleep(.05)
        assert session._tasks and proc.returncode is None
        await asyncio.wait_for(session.close(), 2)
        assert proc.returncode is not None and not session._tasks and session._closed
    asyncio.run(run())


def test_result_drains_large_system_tail_and_waits_for_real_zero_exit():
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"), timeout=3)
        source = ('import json,sys; print(json.dumps(' + repr(RESULT) + '),flush=True); '
                  'tail=json.dumps({"type":"system","subtype":"future_notice","data":"x"*32768})+"\\n"; '
                  '[sys.stdout.write(tail) for _ in range(32)]; sys.stdout.flush()')
        session.process = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", source,
            stdout=asyncio.subprocess.PIPE, start_new_session=True)
        try:
            await session._pump()
            event = session._queue.get_nowait()
            assert event["type"] == "done", event
            assert session.completed(event) and session.process.returncode == 0
            assert event["usage"] == RESULT["usage"] and session._queue.empty()
        finally:
            await session.close()
    asyncio.run(run())


def test_result_without_process_exit_is_timeout_not_success():
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"), timeout=.05)
        source = 'import json,time; print(json.dumps(' + repr(RESULT) + '),flush=True); time.sleep(30)'
        session.process = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", source,
            stdout=asyncio.subprocess.PIPE, start_new_session=True)
        try:
            await session._pump()
            event = session._queue.get_nowait()
            assert event["error"]["code"] == "native_exit_timeout"
            assert event["error"]["diagnostic_stage"] == "exit_wait_timeout"
            assert event["error"]["exception_type"] == "TimeoutError"
            assert session.process.returncode is None and not session.completed(event)
            assert not event.get("safe_fallback") and session._queue.empty()
        finally:
            await session.close()
        assert session.process.returncode != 0
    asyncio.run(run())


def test_long_tool_heartbeat_is_not_a_subagent():
    # Shape captured from Claude Code 2.1.358 after a 30 s MCP call.
    heartbeat = {"type": "tool_progress", "tool_use_id": "toolu_x-heartbeat-0", "tool_name": "mcp__cliweave__bash",
                 "parent_tool_use_id": "toolu_x", "elapsed_time_seconds": 30}

    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"), timeout=3)
        source = ('import json; print(json.dumps(' + repr(heartbeat) + ')); print(json.dumps(' + repr(RESULT) + '),flush=True)')
        session.process = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", source,
            stdout=asyncio.subprocess.PIPE, start_new_session=True)
        try:
            await session._pump()
            event = session._queue.get_nowait()
            assert event["type"] == "done", event
        finally:
            await session.close()
    asyncio.run(run())


@pytest.mark.parametrize("changes,exit_code", [
    ({}, 7), ({"is_error": True}, 0), ({"subtype": "error_during_execution"}, 0),
    ({"permission_denials": [{"tool_name": "synthetic"}]}, 0),
    ({"terminal_reason": "aborted_streaming"}, 0), ({"terminal_reason": "aborted_tools"}, 0),
])
def test_result_failure_or_cancellation_never_becomes_success(changes, exit_code):
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"), timeout=1)
        result = {**RESULT, **changes}
        source = 'import json,sys; print(json.dumps(' + repr(result) + '),flush=True); sys.exit(' + str(exit_code) + ')'
        session.process = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", source,
            stdout=asyncio.subprocess.PIPE, start_new_session=True)
        try:
            await session._pump()
            event = session._queue.get_nowait()
            assert event["type"] == "error" and not session.completed(event), event
            assert not event.get("safe_fallback") and session._queue.empty()
        finally:
            await session.close()
    asyncio.run(run())
