"""Request controls must map to actual capabilities, never silently revert to default sampling or reasoning levels."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from test_interoperability import endpoint, request_body
from test_server import FakeSession

from cliweave import server
from cliweave.accounts import Store
from cliweave.agy_bridge import AgyBridgeSession
from cliweave.bridge import ClaudeBridgeSession
from cliweave.codex_bridge import CodexBridgeSession
from cliweave.protocols import ProtocolError, normalize


@pytest.mark.parametrize("protocol", ["messages", "responses", "chat"])
@pytest.mark.parametrize("field,value", [("temperature", 0.2), ("top_p", 0.9), ("top_k", 5), ("stop", ["END"]), ("stop_sequences", ["END"])])
def test_unimplemented_sampling_controls_reject_before_session(monkeypatch, protocol, field, value):
    FakeSession.instances = []
    monkeypatch.setattr(server, "ClaudeBridgeSession", FakeSession)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(server.create_app()), base_url="http://127.0.0.1") as c:
            body = {**request_body(protocol, "alias"), field: value}
            response = await c.post(endpoint(protocol), json=body)
            assert response.status_code == 400, response.text
            assert field in response.json()["error"]["message"]
            assert not FakeSession.instances
    asyncio.run(run())


@pytest.mark.parametrize("protocol", ["responses", "chat"])
@pytest.mark.parametrize("stop", [None, []])
def test_null_sampling_controls_mean_no_override(protocol, stop):
    body, _ = normalize({**request_body(protocol, "alias"), "temperature": None, "top_p": None, "stop": stop}, protocol)
    assert body["model"] == "alias"


@pytest.mark.parametrize("effort", ["none", "minimal", "low", "medium", "high", "xhigh", "max"])
def test_chat_reasoning_effort_maps_to_canonical_effort(effort):
    body, _ = normalize({**request_body("chat", "alias"), "reasoning_effort": effort}, "chat")
    assert body["output_config"] == {"effort": effort}


@pytest.mark.parametrize("extra", [
    {"reasoning_effort": "turbo"}, {"reasoning_effort": ""}, {"reasoning_effort": False},
    {"reasoning": {"effort": []}}, {"reasoning": "high"},
    {"reasoning_effort": "low", "reasoning": {"effort": "high"}},
])
def test_invalid_or_conflicting_effort_is_not_ignored(extra):
    with pytest.raises(ProtocolError):
        normalize({**request_body("chat", "alias"), **extra}, "chat")


def forbidden(*args, **kwargs):
    raise AssertionError("Unsupported controls must not start native clients or authentication checks")


@pytest.mark.parametrize("backend", [ClaudeBridgeSession, CodexBridgeSession, AgyBridgeSession])
def test_plugin_sampling_controls_also_fail_before_native_start(monkeypatch, backend):
    monkeypatch.setattr("cliweave.agy_bridge.agy_command", forbidden)
    connection = SimpleNamespace(prepare_session=forbidden, session_status=forbidden)
    async def run():
        session = backend(SimpleNamespace(model="fixture"), connection=connection)
        try:
            result = await session.start({"messages": [{"role": "user", "content": "x"}], "temperature": 0.1})
            assert result["type"] == "error" and result["error"]["code"] == "unsupported_request_option"
            assert session.process is None and session._tmp is None
        finally:
            await session.close()
    asyncio.run(run())


@pytest.mark.parametrize("backend,effort", [(ClaudeBridgeSession, "minimal"), (AgyBridgeSession, "high"), (CodexBridgeSession, "turbo")])
def test_backend_specific_effort_cannot_silently_use_defaults(monkeypatch, backend, effort):
    monkeypatch.setattr("cliweave.agy_bridge.agy_command", forbidden)
    connection = SimpleNamespace(prepare_session=forbidden, session_status=forbidden)
    async def run():
        session = backend(SimpleNamespace(model="fixture"), connection=connection)
        try:
            result = await session.start({"messages": [{"role": "user", "content": "x"}], "output_config": {"effort": effort}})
            assert result["type"] == "error" and result["error"]["code"] == "unsupported_request_option"
            assert session.process is None and session._tmp is None
        finally:
            await session.close()
    asyncio.run(run())


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_strict_generation_guarantee_is_not_replaced_with_postvalidation(protocol):
    spec = {"name": "probe", "parameters": {"type": "object"}, "strict": True}
    tool = {"type": "function", "function": spec} if protocol == "chat" else {"type": "function", **spec}
    with pytest.raises(ProtocolError, match="strict"):
        normalize({**request_body(protocol, "alias"), "tools": [tool]}, protocol)


@pytest.mark.parametrize("strict", [None, False])
def test_non_strict_function_tools_remain_supported(strict):
    tool = {"type": "function", "name": "probe", "parameters": {"type": "object"}, "strict": strict}
    body, _ = normalize({**request_body("responses", "alias"), "tools": [tool]}, "responses")
    assert body["tools"][0]["name"] == "probe"


def test_plain_custom_text_format_remains_supported():
    tool = {"type": "custom", "name": "probe", "format": {"type": "text"}}
    body, mapping = normalize({**request_body("responses", "alias"), "tools": [tool]}, "responses")
    assert mapping["probe"] == "custom" and body["tools"][0]["description"] == ""


@pytest.mark.parametrize("historical", [False, True])
def test_running_tool_result_does_not_complete_or_consume_pending(monkeypatch, historical):
    FakeSession.instances, FakeSession.mode = [], "tool"
    monkeypatch.setattr(server, "ClaudeBridgeSession", FakeSession)
    async def run():
        app = server.create_app()
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as c:
            body = request_body("messages", "alias", tools=True)
            first = await c.post("/v1/messages", json=body)
            assert first.status_code == 200
            session = FakeSession.instances[0]
            pending = set(session.pending)
            follow = {**body, "messages": body["messages"] + [
                {"role": "assistant", "content": first.json()["content"]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": next(iter(pending)), "status": "running"}]}]}
            if historical:
                follow["messages"] += [{"role": "assistant", "content": "Previous turn text"}, {"role": "user", "content": "New question"}]
            response = await c.post("/v1/messages", json=follow)
            assert response.status_code == 400, response.text
            assert session.pending == pending and not session.sent and not session.closed
    asyncio.run(run())


@pytest.mark.parametrize("control,value", [("max_tokens", 123), ("output_config", {"effort": "high"}), ("system", "changed policy")])
def test_changed_process_controls_cannot_silently_consume_tool_result(monkeypatch, control, value):
    FakeSession.instances, FakeSession.mode = [], "tool"
    monkeypatch.setattr(server, "ClaudeBridgeSession", FakeSession)
    async def run():
        app = server.create_app()
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as c:
            body = {**request_body("messages", "alias", tools=True), "system": "original policy", "output_config": {"effort": "low"}}
            body["messages"].insert(0, {"role": "system", "content": "initial inline policy"})
            first = await c.post("/v1/messages", json=body)
            session = FakeSession.instances[0]
            pending = set(session.pending)
            follow = {**body, "messages": body["messages"] + [{"role": "assistant", "content": first.json()["content"]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": next(iter(pending)), "content": "result"}]}]}
            changed = {**follow, control: value}
            response = await c.post("/v1/messages", json=changed)
            assert response.status_code == 400 and response.json()["error"]["type"] == "continuation_control_changed", response.text
            assert session.pending == pending and not session.sent and not session.closed
            correct = {**follow, "system": [{"type": "text", "text": "original policy", "cache_control": {"type": "ephemeral"}}]}
            final = await c.post("/v1/messages", json=correct)
            assert final.status_code == 200 and len(session.sent) == 1 and len(FakeSession.instances) == 1
    asyncio.run(run())


@pytest.mark.parametrize("position", ["historical", "trailing"])
def test_changed_inline_system_context_is_forwarded_to_the_native_process(monkeypatch, position):
    FakeSession.instances, FakeSession.mode = [], "tool"
    monkeypatch.setattr(server, "ClaudeBridgeSession", FakeSession)
    async def run():
        app = server.create_app()
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as c:
            body = {**request_body("messages", "alias", tools=True), "system": "original policy"}
            body["messages"].insert(0, {"role": "system", "content": "initial inline policy"})
            first = await c.post("/v1/messages", json=body)
            assert first.status_code == 200
            session = FakeSession.instances[0]
            pending = set(session.pending)
            follow = {**body, "messages": body["messages"] + [{"role": "assistant", "content": first.json()["content"]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": next(iter(pending)), "content": "result"}]}]}
            if position == "historical":
                follow["messages"][0] = {"role": "system", "content": "changed inline policy"}
                expected = "changed inline policy"
            else:
                follow["messages"].append({"role": "system", "content": "trailing inline policy"})
                expected = "trailing inline policy"
            response = await c.post("/v1/messages", json=follow)
            assert response.status_code == 200, response.text
            assert len(session.sent) == 1
            assert expected in str(session.continued["messages"][-1])
    asyncio.run(run())


def test_declared_capabilities_match_rejected_request_controls(tmp_path):
    store = Store(tmp_path / "state")
    app = server.create_app(store=store, api_key="client", management_key="admin")
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as c:
            response = await c.get("/v0/management/capabilities", headers={"x-api-key": "admin"})
            assert response.status_code == 200
            capabilities = response.json()
            for key in ("native_sampling_controls", "strict_tool_generation", "custom_grammar", "async_tool_results"):
                assert capabilities[key] is False
            assert capabilities["merged_readonly_question"] is True
    asyncio.run(run())


def test_custom_grammar_is_not_downgraded_to_description_text():
    tool = {"type": "custom", "name": "probe", "format": {"type": "grammar", "syntax": "regex", "definition": "[a-z]+"}}
    with pytest.raises(ProtocolError, match="grammar"):
        normalize({**request_body("responses", "alias"), "tools": [tool]}, "responses")
