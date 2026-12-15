"""桥核心历史续接、图像转换和丢失会话边界；不请求真实模型。"""
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from cliweave.bridge import ClaudeBridgeSession, _mcp_content, importable_history


def test_compact_history_preserves_tool_order_and_text():
    from cliweave.rpc_bridge import history_prompt

    messages = [{"role": "assistant", "content": [{"type": "tool_use", "id": "call", "input": {"q": "a, b: c"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call", "content": "中文  \n🚀"}]}]
    body = {"messages": messages, "tool_choice": {"type": "none"}, "system": "原文", "max_tokens": 2048}
    prompt = history_prompt(body)
    expected = {"system": "原文", "messages": messages, "tool_choice": {"type": "none"}, "max_output_tokens_hint": 2048}
    assert json.loads(prompt) == expected
    assert len(prompt.encode()) < len(json.dumps(expected, ensure_ascii=False).encode())


def test_mixed_user_message_is_preserved_in_tool_continuation():
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="claude-opus-5-5"))
        session.continuation({"messages": [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "call"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call", "content": "结果"},
                                           {"type": "text", "text": "同条消息里的新提醒"}]},
            {"role": "user", "content": "后续补充"}]})
        future = asyncio.get_running_loop().create_future()
        session._waiters["call"] = future
        await session.send({"id": "call", "content": [{"type": "text", "text": "结果"}]})
        result = await future
        text = json.dumps(result, ensure_ascii=False)
        assert "同条消息里的新提醒" in text and "后续补充" in text
        assert "tool_result" not in result["content"][1]["text"]
        assert not session._continuation
        await session.close()
    asyncio.run(run())


def test_anthropic_tool_image_is_converted_to_real_mcp_image():
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "c3ludGhldGlj"}}
    assert _mcp_content([image]) == [{"type": "image", "mimeType": "image/png", "data": "c3ludGhldGlj"}]
    with pytest.raises(ValueError):
        _mcp_content([{"type": "image", "source": {"type": "url", "url": "https://example.invalid/image"}}])
    assert "tool_reference" in _mcp_content([{"type": "tool_reference", "tool_name": "Read"}])[0]["text"]


@pytest.mark.parametrize("call_id,expected", [("external_completed", True), ("toolu_cw_lost", False)])
def test_import_does_not_restart_lost_native_tools(call_id, expected):
    result = {"type": "tool_result", "tool_use_id": call_id}
    body = {"messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": call_id}]}]}
    assert importable_history(body, [result]) is expected
    assert not importable_history(body, [{**result, "tool_use_id": "other"}])


def test_schema_external_ref_never_fetches_or_hands_out_tool(monkeypatch):
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="claude-opus-5-5"))
        session._names = {"t0": {"name": "Read", "input_schema": {"$ref": "https://example.invalid/schema"}}}
        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("schema 不得访问网络"))
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps({"id": 1, "method": "tools/call", "params": {"name": "t0", "arguments": {}}}).encode() + b"\n")
        reader.feed_eof()
        output = []
        async def noop():
            pass
        writer = SimpleNamespace(write=output.append, drain=noop, close=lambda: None, wait_closed=noop)
        await asyncio.create_task(session._rpc(reader, writer))
        assert "error" in json.loads(output[0]) and not session._waiters and session._queue.empty()
        await session.close()
    asyncio.run(run())


def test_successful_result_can_wait_longer_than_five_seconds_for_real_exit():
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"), timeout=8)
        source = ('import json,time; print(json.dumps({"type":"result","subtype":"success","is_error":False}),flush=True); '
                  'time.sleep(5.2)')
        session.process = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", source,
            stdout=asyncio.subprocess.PIPE, start_new_session=True)
        try:
            await session._pump()
            event = session._queue.get_nowait()
            assert event["type"] == "done", event
            assert session.completed(event) and session.process.returncode == 0
        finally:
            await session.close()
    asyncio.run(run())


def test_success_requires_real_process_and_success_event():
    session = ClaudeBridgeSession(SimpleNamespace(model="claude-opus-5-5"))
    event = {"type": "done", "status": "success", "native_exit_code": 0}
    assert not session.completed(event)
    session.process = SimpleNamespace(returncode=1)
    assert not session.completed(event)
    session.process.returncode = 0
    assert session.completed(event)
    session._failed = True
    assert not session.completed(event)
