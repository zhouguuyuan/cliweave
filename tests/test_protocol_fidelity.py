"""Protect harness ordering, tool identity, usage, SSE boundaries, and visible history continuation."""
import asyncio
import json
from types import SimpleNamespace
from typing import ClassVar

import httpx
import pytest
from fastapi.responses import StreamingResponse
from test_server import FakeSession

from cliweave import server
from cliweave.codex_bridge import CodexBridgeSession
from cliweave.protocols import (
    finish_chat,
    message_events,
    normalize,
    openai_usage,
    translate_stream,
)
from cliweave.response_history import HistoryError, ResponseHistory


def test_role_order_namespace_choice_and_tool_error_are_preserved():
    body, _ = normalize({"model": "m", "messages": [
        {"role": "user", "content": "first"}, {"role": "developer", "content": "new policy"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "id", "function": {"name": "run", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "id", "content": "denied", "is_error": True}]}, "chat")
    assert [m["role"] for m in body["messages"]] == ["user", "system", "assistant", "user"]
    assert body["messages"][1]["cliweave_original_role"] == "developer" and body["system"] == ""
    assert body["messages"][-1]["content"][0]["is_error"] is True
    body, _ = normalize({"model": "m", "input": "x", "tools": [{"type": "namespace", "name": "files", "tools": [
        {"type": "function", "name": "read", "parameters": {"type": "object"}}]}],
        "tool_choice": {"type": "function", "namespace": "files", "name": "read"}}, "responses")
    assert body["tool_choice"]["name"] == "files/read"


def test_cached_usage_is_not_lost_or_double_counted():
    raw = {"input_tokens": 5, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 2, "output_tokens": 3, "reasoning_tokens": 1}
    result = openai_usage(raw)
    assert result["input_tokens"] == 17 and result["total_tokens"] == 20
    assert result["input_tokens_details"]["cached_tokens"] == 10
    chat = finish_chat({"model": "m", "content": [], "usage": raw})
    assert chat["usage"]["prompt_tokens"] == 17 and chat["usage"]["completion_tokens_details"]["reasoning_tokens"] == 1
    async def run():
        session = CodexBridgeSession(SimpleNamespace(model="m"))
        await session.native_event({"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"last": {
            "inputTokens": 17, "cachedInputTokens": 10, "outputTokens": 3}}}})
        assert session.usage["input_tokens"] == 7 and openai_usage(session.usage)["input_tokens"] == 17
        await session.close()
    asyncio.run(run())


def test_sse_handles_split_utf8_crlf_and_rejects_truncation():
    async def run():
        row = {"type": "text", "text": "中文增量"}
        raw = (": heartbeat\r\ndata:" + json.dumps(row, ensure_ascii=False) + "\r\n\r\n").encode()
        async def bytes_():
            for value in raw:
                yield bytes([value])
        assert [e async for e in message_events(StreamingResponse(bytes_()))] == [row]
        async def cut():
            yield b'event: message_start\ndata: {"type":"message_start"}\n\n'
        frames = "".join([e async for e in translate_stream(StreamingResponse(cut()), "responses", "m", {})])
        assert "response.failed" in frames and "response.completed" not in frames
    asyncio.run(run())


@pytest.fixture
def app(monkeypatch):
    class Capture(FakeSession):
        bodies: ClassVar[list] = []
        async def start(self, body):
            self.bodies.append(body)
            return await super().start(body)
    FakeSession.mode = "text"
    Capture.instances = []
    monkeypatch.setattr(server, "ClaudeBridgeSession", Capture)
    return server.create_app(), Capture


def test_response_history_owner_and_visible_continuation(app):
    gateway, capture = app
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway), base_url="http://127.0.0.1", headers={"x-session-id": "owner"}) as c:
            first = await c.post("/v1/responses", json={"model": "m", "input": "first", "store": True})
            payload = first.json()
            assert payload["store"] is True and payload["metadata"]["cliweave_history"] == "memory-visible-only"
            second = await c.post("/v1/responses", json={"previous_response_id": payload["id"], "input": "second"})
            assert second.status_code == 200, second.text
            assert [m["role"] for m in capture.bodies[-1]["messages"]] == ["user", "assistant", "user"]
            denied = await c.post("/v1/responses", json={"previous_response_id": payload["id"], "input": "other"}, headers={"x-session-id": "wrong"})
            assert denied.status_code == 409 and len(capture.bodies) == 2
    asyncio.run(run())


def test_continuation_without_new_input_never_replays_history(app):
    gateway, capture = app

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway), base_url="http://127.0.0.1") as c:
            first = await c.post("/v1/responses", json={"model": "m", "input": "first", "store": True})
            ref = {"previous_response_id": first.json()["id"]}
            for change in ({}, {"input": []}, {"input": ""}, {"input": " \r\n\t"},
                           {"input": [{"role": "user"}]}, {"input": [{"role": "user", "content": []}]},
                           {"input": [{"role": "developer", "content": ""}, {"role": "user", "content": [
                               {"type": "input_text", "text": ""}, {"type": "text", "text": "　"}]}]},
                           {"input": [{"type": "reasoning", "summary": [{"type": "summary_text", "text": " "}]}]},
                           {"input": [{"type": "reasoning", "summary": [], "encrypted_content": "opaque"}]},
                           {"input": [{"type": "additional_tools", "role": "developer", "tools": []}]},
                           {"input": "new", "previous_response_id": False, "model": "m"}):
                reply = await c.post("/v1/responses", json={**ref, **change, "stream": True})
                assert reply.status_code == 409 and reply.json()["error"]["type"] == "invalid_previous_response"
            assert len(capture.bodies) == 1
            assert (await c.post("/v1/responses", json={**ref, "input": "new"})).status_code == 200
    asyncio.run(run())


def test_snapshots_exclude_envelope_extras_but_keep_visible_payloads(app):
    gateway, capture = app
    cache = gateway.state.response_history
    cache.max_bytes = 2048
    private = "opaque-sentinel" * 2048
    text = "  signature and encrypted_content are caller text  "

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway), base_url="http://127.0.0.1") as c:
            first = await c.post("/v1/responses", json={"model": "m", "store": True, "input": [
                {"role": "developer", "content": "keep project rules", "provider_state": private},
                {"role": "user", "encrypted_content": private, "content": [
                    {"type": "input_text", "text": text, "signature": private}]}]})
            assert first.json()["store"] is True
            follow = {"previous_response_id": first.json()["id"], "input": [
                {"role": "user", "content": ""}, {"role": "user", "content": "  next  "}]}
            assert private not in json.dumps(cache.expand(follow, None))
            assert (await c.post("/v1/responses", json=follow)).status_code == 200
            restored = capture.bodies[-1]["messages"]
            assert restored[:2] == capture.bodies[0]["messages"]
            assert restored[1]["content"][0]["text"] == text
            assert restored[-1]["content"] == "  next  "
    asyncio.run(run())


def test_history_tool_envelopes_keep_arguments_not_provider_extras():
    cache = ResponseHistory()
    args = '{"signature":"user data", "encrypted_content":"payload"}'
    items = [
        {"type": "function_call", "call_id": "a", "name": "read", "namespace": "files", "arguments": args},
        {"type": "function_call_output", "call_id": "a", "output": [{"type": "input_text", "text": "failed"}], "is_error": True},
        {"type": "custom_tool_call", "call_id": "b", "name": "patch", "input": " raw text "},
        {"type": "custom_tool_call_output", "call_id": "b", "output": ""},
        {"role": "assistant", "tool_calls": [{"type": "function", "id": "c", "function": {"name": "read", "arguments": args}}]},
        {"role": "tool", "tool_call_id": "c", "content": "ok"}]
    incoming = [{**item, "signature": "ignored"} for item in items]
    incoming[1]["output"] = [{**items[1]["output"][0], "encrypted_content": "ignored"}]
    incoming[4]["tool_calls"] = [{**items[4]["tool_calls"][0], "signature": "ignored"}]
    assert cache.save({"store": True, "model": "m", "input": incoming}, {"id": "one", "status": "completed", "output": []}, None)
    assert cache.expand({"previous_response_id": "one", "input": "next"}, None)["input"][:-1] == items


def test_stored_branches_share_bytes_not_controls_or_mutable_history(app):
    gateway, capture = app
    cache = gateway.state.response_history
    cache.ttl = 120
    cache.max_entries = 2
    long_text = "工具🚀" * 6000

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway), base_url="http://127.0.0.1") as c:
            first = await c.post("/v1/responses", json={"model": "m", "input": long_text, "store": True, "instructions": "old"})
            root = first.json()["id"]
            assert first.json()["metadata"]["cliweave_history_ttl_seconds"] == "120"
            head, = cache.entries[root]["segments"]
            children = []
            for name in ("left", "right"):
                reply = await c.post("/v1/responses", json={"previous_response_id": root, "store": True, "stream": True,
                    "input": [{"type": "reasoning", "summary": [], "encrypted_content": "not saved"},
                              {"role": "user", "content": name}]})
                final = [json.loads(line[6:]) for line in reply.text.splitlines() if line.startswith("data: ")][-1]["response"]
                children.append(final["id"])
                assert cache.entries[final["id"]]["segments"][0] is head
                assert not capture.bodies[-1]["system"]
            assert list(cache.entries) == children
            logical = 0
            for child, name in zip(children, ("left", "right")):
                query = {"previous_response_id": child, "input": "next"}
                stored = cache.expand(query, None)["input"][:-1]
                assert len(stored) == 4 and stored[0]["content"] == long_text and stored[2]["content"] == name
                logical += len(json.dumps(stored, ensure_ascii=False).encode())
                stored[0].clear()
            assert cache.bytes == logical
            again = await c.post("/v1/responses", json={"previous_response_id": children[1], "input": "next", "store": True})
            assert again.json()["store"] is True
            assert [m["role"] for m in capture.bodies[-1]["messages"]] == ["user", "assistant", "user", "assistant", "user"]
            cache.max_bytes = logical // 4
            over = await c.post("/v1/responses", json={"previous_response_id": again.json()["id"], "input": "last", "store": True})
            assert over.status_code == 200 and over.json()["store"] is False and "metadata" not in over.json()
    asyncio.run(run())


def test_lite_tools_are_per_turn_not_stored_history(app):
    gateway, capture = app
    def request(name):
        return [{"type": "additional_tools", "role": "developer", "tools": [{"type": "function", "name": name}]},
                {"role": "user", "content": "question"}]
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway), base_url="http://127.0.0.1") as c:
            first = await c.post("/v1/responses", json={"model": "m", "input": request("one"), "store": True})
            previous = first.json()["id"]
            for items in (request("two"), "no tools"):
                result = await c.post("/v1/responses", json={"previous_response_id": previous, "input": items})
                assert result.status_code == 200, result.text
                assert [m["role"] for m in capture.bodies[-1]["messages"]] == ["user", "assistant", "user"]
            assert [[t["name"] for t in b["tools"]] for b in capture.bodies] == [["one"], ["two"], []]
    asyncio.run(run())


def test_response_history_accepts_and_rejects_equivalent_native_session_headers(app):
    gateway, capture = app
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway), base_url="http://127.0.0.1") as client:
            first = await client.post("/v1/responses", json={"model": "m", "input": "first", "store": True},
                                      headers={"x-claude-code-session-id": "native-one"})
            previous = first.json()["id"]
            denied = await client.post("/v1/responses", json={"previous_response_id": previous, "input": "other"},
                                      headers={"x-claude-code-session-id": "native-two"})
            assert denied.status_code == 409 and len(capture.bodies) == 1
            accepted = await client.post("/v1/responses", json={"previous_response_id": previous, "input": "second"},
                                         headers={"x-claude-code-session-id": "native-one"})
            assert accepted.status_code == 200
    asyncio.run(run())


@pytest.mark.parametrize("identity", ["user", "metadata"])
def test_response_history_body_owner_matches_execution_scope(app, identity):
    gateway, capture = app
    def scope(user):
        return {"user": user} if identity == "user" else {"metadata": {"user_id": user}}
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway), base_url="http://127.0.0.1") as client:
            first = await client.post("/v1/responses", json={"model": "m", "input": "first", "store": True, **scope("one")})
            previous = first.json()["id"]
            assert capture.bodies[-1]["metadata"]["user_id"] == "one"
            denied = await client.post("/v1/responses", json={"previous_response_id": previous, "input": "other", **scope("two")})
            assert denied.status_code == 409 and len(capture.bodies) == 1
            accepted = await client.post("/v1/responses", json={"previous_response_id": previous, "input": "second", **scope("one")})
            assert accepted.status_code == 200
    asyncio.run(run())


@pytest.mark.parametrize("output", ["tool result", "", []])
def test_response_history_tool_and_stream_continuation(app, output):
    gateway, capture = app
    async def run():
        FakeSession.mode = "tool"
        tool = {"type": "function", "name": "Read", "parameters": {"type": "object"}}
        async with gateway.router.lifespan_context(gateway), httpx.AsyncClient(transport=httpx.ASGITransport(gateway), base_url="http://127.0.0.1") as c:
            first = await c.post("/v1/responses", json={"model": "m", "input": "first", "store": True, "stream": True, "tools": [tool]})
            rows = [json.loads(line[6:]) for line in first.text.splitlines() if line.startswith("data: ")]
            result = rows[-1]["response"]
            assert result["store"] is True
            second = await c.post("/v1/responses", json={"previous_response_id": result["id"], "tools": [tool], "input": [
                {"type": "function_call_output", "call_id": result["output"][0]["call_id"], "output": output}]})
            assert second.status_code == 200, second.text
            assert len(capture.instances) == 1 and capture.instances[0].sent[0]["id"] == "toolu_cw_synthetic"
    asyncio.run(run())


def test_chat_stream_requested_usage_chunk(app):
    gateway, _ = app
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway), base_url="http://127.0.0.1") as c:
            response = await c.post("/v1/chat/completions", json={"model": "m", "messages": [{"role": "user", "content": "test"}],
                "stream": True, "stream_options": {"include_usage": True}})
            rows = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ") and "[DONE]" not in line]
            assert rows[-1]["choices"] == [] and rows[-1]["usage"]["total_tokens"] == 10
    asyncio.run(run())


def test_history_snapshot_isolated_on_save_and_every_read(monkeypatch):
    clock = [0]
    monkeypatch.setattr("cliweave.response_history.time.monotonic", lambda: clock[0])
    cache = ResponseHistory(ttl=5)
    body = {"store": True, "model": "m", "input": [{"content": [{"text": "中文🚀"}]}]}
    response = {"status": "completed", "id": "a", "output": [{"text": "原始回复"}]}
    assert cache.save(body, response, "owner")
    size = cache.bytes
    assert not ResponseHistory(max_bytes=size - 1).save(body, response, "owner")
    clock[0] = 2
    assert cache.save(body, {**response, "id": "b"}, "owner")
    body["input"][0]["content"].clear()
    response["output"][0]["text"] = "新回复"
    request = {"previous_response_id": "b", "input": "继续"}
    cache.expand(request, "owner")["input"][0].clear()
    clock[0] = 5
    restored = cache.expand(request, "owner")["input"]
    assert restored[:2] == [{"content": [{"text": "中文🚀"}]}, {"text": "原始回复"}]
    assert cache.bytes == size and list(cache.entries) == ["b"]


def test_history_eviction_expiry_and_store_false():
    cache = ResponseHistory(max_entries=1)
    body = {"model": "m", "input": "one", "store": True}
    def response(key):
        return {"id": key, "status": "completed", "output": [{"role": "assistant", "content": "answer"}]}
    assert cache.save(body, response("a"), "owner")
    assert cache.save(body, response("b"), "owner")
    with pytest.raises(HistoryError):
        cache.expand({"previous_response_id": "a", "input": "x"}, "owner")
    cache.ttl = 0
    with pytest.raises(HistoryError):
        cache.expand({"previous_response_id": "b", "input": "x"}, "owner")
    assert not cache.save({**body, "store": False}, response("c"), "owner")


def test_large_history_keeps_uncompressed_budget_and_owner():
    text = "工具结果🚀" * 6000
    body = {"store": True, "input": text, "model": "m"}
    response = {"status": "completed", "id": "a", "output": []}
    logical = len(json.dumps(ResponseHistory.items(text), ensure_ascii=False).encode())
    cache = ResponseHistory(max_bytes=logical)
    assert cache.save(body, response, "one")
    part, = cache.entries["a"]["segments"]
    assert len(part.data) < logical == part.size == cache.bytes
    query = {"previous_response_id": "a", "input": "more"}
    with pytest.raises(HistoryError):
        cache.expand(query, "two")
    assert cache.expand(query, "one")["input"][0]["content"] == text
    assert cache.save(body, {**response, "id": "b"}, "one")
    assert list(cache.entries) == ["b"] and cache.bytes == logical
    assert not ResponseHistory(max_bytes=logical - 1).save(body, response, "one")


def test_rpc_prefix_is_stable_without_rewriting_tool_inputs():
    from cliweave.rpc_bridge import history_prompt

    block = {"type": "tool_use", "id": "x", "input": {"z": 1, "a": 2}}
    left = history_prompt({"messages": [{"role": "assistant", "content": [block]}]})
    right = history_prompt({"messages": [{"content": [block], "role": "assistant"}]})
    assert left == right and '"input":{"z":1,"a":2}' in left
