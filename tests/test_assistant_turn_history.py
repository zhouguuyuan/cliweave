"""Native same-role logical turns must preserve tool pairing across split Responses output items."""
import asyncio
from copy import deepcopy

import httpx
import pytest
from test_server import FakeSession, continued, tool_body

from cliweave import server
from cliweave.bridge import importable_history
from cliweave.protocols import coalesce_messages, normalize


def history(protocol, *, question=False):
    tools = [{"name": name, "input_schema": {"type": "object"}} for name in ("Read", "Other")]
    calls = [{"type": "tool_use", "id": f"external-{i}", "name": name, "input": {"path": str(i)}}
             for i, name in enumerate(("Read", "Other"))]
    results = [{"type": "tool_result", "tool_use_id": call["id"], "content": "already completed"} for call in calls]
    chunks = ["before", calls[0], "between", calls[1], "after"]
    if protocol == "messages":
        messages = [{"role": "user", "content": "original question"}]
        messages += [{"role": "assistant", "content": chunk if isinstance(chunk, str) else [chunk]} for chunk in chunks]
        messages += [{"role": "user", "content": [result]} for result in results]
        body = {"model": "official-alias", "max_tokens": 64, "messages": messages, "tools": tools}
    elif protocol == "responses":
        inputs = [{"role": "user", "content": "original question"}]
        for chunk in chunks:
            if isinstance(chunk, str):
                inputs.append({"type": "message", "id": "msg_" + chunk, "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": chunk, "annotations": []}]})
            else:
                inputs.append({"type": "function_call", "id": "fc_" + chunk["id"], "call_id": chunk["id"],
                    "name": chunk["name"], "arguments": '{"path":"' + chunk["input"]["path"] + '"}', "status": "completed"})
        inputs += [{"type": "function_call_output", "call_id": result["tool_use_id"], "output": result["content"]} for result in results]
        body = {"model": "official-alias", "max_output_tokens": 64, "input": inputs,
            "tools": [{"type": "function", "name": tool["name"], "parameters": tool["input_schema"]} for tool in tools]}
    else:
        messages = [{"role": "user", "content": "original question"}]
        for chunk in chunks:
            if isinstance(chunk, str):
                messages.append({"role": "assistant", "content": chunk})
            else:
                messages.append({"role": "assistant", "content": None, "tool_calls": [{"id": chunk["id"], "type": "function",
                    "function": {"name": chunk["name"], "arguments": '{"path":"' + chunk["input"]["path"] + '"}'}}]})
        messages += [{"role": "tool", "tool_call_id": result["tool_use_id"], "content": result["content"]} for result in results]
        body = {"model": "official-alias", "max_completion_tokens": 64, "messages": messages,
            "tools": [{"type": "function", "function": {"name": tool["name"], "parameters": tool["input_schema"]}} for tool in tools]}
    if question:
        key = "input" if protocol == "responses" else "messages"
        body[key].append({"role": "user", "content": "new readonly question"})
    return body


def assert_complete_turn(body, question=False):
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"] + (["user"] if question else [])
    content = body["messages"][1]["content"]
    assert [block["type"] for block in content] == ["text", "tool_use", "text", "tool_use", "text"]
    assert [block["text"] for block in content if block["type"] == "text"] == ["before", "between", "after"]
    assert [block["id"] for block in content if block["type"] == "tool_use"] == ["external-0", "external-1"]


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_split_assistant_output_is_one_ordered_turn_without_mutating_input(protocol):
    request = history(protocol)
    original = deepcopy(request)
    body, _ = normalize(request, protocol)
    assert_complete_turn(body)
    _, _, results = server._validate(body)
    assert importable_history(body, results)
    assert request == original


def test_shared_coalescer_is_idempotent_and_does_not_mutate_native_history():
    body = history("messages", question=True)
    original = deepcopy(body)
    merged = coalesce_messages(body["messages"])
    assert_complete_turn({"messages": merged}, question=True)
    assert body == original
    assert coalesce_messages(merged) == merged


def test_messages_entry_also_observes_native_adjacent_assistant_semantics():
    body = history("messages")
    _, _, results = server._validate(body)
    assert_complete_turn(body)
    assert importable_history(body, results)


def test_system_or_user_boundaries_are_not_crossed():
    request = {"model": "m", "messages": [
        {"role": "user", "content": "first"}, {"role": "assistant", "content": "first answer"},
        {"role": "developer", "content": "new policy"}, {"role": "assistant", "content": "next answer"},
        {"role": "user", "content": "new question"}, {"role": "assistant", "content": "last answer"}]}
    body, _ = normalize(request, "chat")
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "system", "assistant", "user", "assistant"]
    assert body["messages"][2]["cliweave_original_role"] == "developer"


@pytest.mark.parametrize("protocol", ["messages", "responses", "chat"])
@pytest.mark.parametrize("locked", [False, True])
def test_fragmented_history_side_question_keeps_unrelated_pending(monkeypatch, protocol, locked):
    class Capture(FakeSession):
        async def start(self, body):
            self.body = deepcopy(body)
            return await super().start(body)
    Capture.instances, Capture.mode = [], "tool"
    monkeypatch.setattr(server, "ClaudeBridgeSession", Capture)

    async def run():
        app = server.create_app()
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app),
                base_url="http://127.0.0.1", headers={"x-session-id": "shared"}) as client:
            request = tool_body()
            first = await client.post("/v1/messages", json=request)
            assert first.status_code == 200
            main = Capture.instances[0]
            pending = set(main.pending)
            if locked:
                await main.lock.acquire()
            side = {**history(protocol, question=True), "tools": [], "stream": True}
            Capture.mode = "text"
            path = {"messages": "/v1/messages", "responses": "/v1/responses", "chat": "/v1/chat/completions"}[protocol]
            response = await client.post(path, json=side)
            assert response.status_code == 200, response.text
            terminal = {"messages": "event: message_stop", "responses": "event: response.completed", "chat": "data: [DONE]"}[protocol]
            assert terminal in response.text
            assert len(Capture.instances) == 2
            assert_complete_turn(Capture.instances[1].body, question=True)
            assert main.pending == pending and not main.sent and not main.closed
            assert main.lock.locked() is locked
            if locked:
                main.lock.release()
            final = await client.post("/v1/messages", json=continued(request, first.json()))
            assert final.status_code == 200 and len(main.sent) == 1 and main.closed
            assert not app.state.sessions
    asyncio.run(run())
