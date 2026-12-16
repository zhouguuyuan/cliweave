"""Three frontend protocols and three backend dispatches cover tool affinity, authentication, and failed streams."""
import asyncio
import json

import httpx
import pytest
from test_server import FakeSession

from cliweave import server
from cliweave.accounts import Store
from cliweave.protocols import ProtocolError, normalize


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    FakeSession.instances, FakeSession.mode = [], "text"
    monkeypatch.setattr(server, "ClaudeBridgeSession", FakeSession)
    monkeypatch.setattr("cliweave.codex_bridge.CodexBridgeSession", FakeSession)
    monkeypatch.setattr("cliweave.agy_bridge.AgyBridgeSession", FakeSession)
    store = Store(tmp_path)
    for provider in ("claude", "codex", "agy"):
        store.add_account(provider, provider)
        store.route(provider, provider, "native-fixture")
    app = server.create_app(store=store, api_key="client-secret", management_key="management-secret")
    return app, store


def request_body(protocol, model, stream=False, tools=False):
    body = {"model": model, "stream": stream}
    if protocol == "messages":
        body.update(max_tokens=64, messages=[{"role": "user", "content": "Test"}])
    elif protocol == "responses":
        body["input"] = [{"role": "user", "content": "Test"}]
    else:
        body["messages"] = [{"role": "user", "content": "Test"}]
    if tools:
        if protocol == "messages":
            body["tools"] = [{"name": "Read", "input_schema": {"type": "object"}}]
        elif protocol == "responses":
            body["tools"] = [{"type": "function", "name": "Read", "parameters": {"type": "object"}}]
        else:
            body["tools"] = [{"type": "function", "function": {"name": "Read", "parameters": {"type": "object"}}}]
    return body


def endpoint(protocol):
    return "/v1/" + {"messages": "messages", "responses": "responses", "chat": "chat/completions"}[protocol]


@pytest.mark.parametrize("provider", ["claude", "codex", "agy"])
@pytest.mark.parametrize("protocol", ["messages", "responses", "chat"])
def test_text_routing_and_incremental_stream(gateway, provider, protocol):
    app, store = gateway
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1",
                                     headers={"authorization": "Bearer client-secret"}) as client:
            plain = await client.post(endpoint(protocol), json=request_body(protocol, provider))
            assert plain.status_code == 200, plain.text
            assert "FirstSecond" in plain.text
            assert plain.headers["x-cliweave-account"] == provider
            assert FakeSession.instances[-1].target.account.provider == provider
            stream = await client.post(endpoint(protocol), json=request_body(protocol, provider, True))
            assert stream.status_code == 200
            if protocol == "responses":
                rows = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
                deltas = [r["delta"] for r in rows if r["type"] == "response.output_text.delta"]
                assert deltas == ["First", "Second"]
                assert rows[-1]["type"] == "response.completed"
                assert rows[-1]["response"]["output"][0]["id"] == next(r["item"]["id"] for r in rows if r["type"] == "response.output_item.added")
            elif protocol == "chat":
                assert stream.text.endswith("data: [DONE]\n\n")
                assert '"content": "First"' in stream.text and '"content": "Second"' in stream.text
            else:
                assert stream.text.count('"type": "text_delta"') == 2
        assert not app.state.sessions
        assert sum(row["count"] for row in store.statistics() if row["outcome"] == "success") == 2
    asyncio.run(run())


@pytest.mark.parametrize("protocol", ["messages", "responses", "chat"])
def test_tool_roundtrip_same_process_and_disabled_account(gateway, protocol):
    app, store = gateway
    FakeSession.mode = "tool"
    async def run():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1",
                headers={"authorization": "Bearer client-secret", "x-session-id": "conversation"}) as client:
            body = request_body(protocol, "codex", tools=True)
            first = await client.post(endpoint(protocol), json=body)
            assert first.status_code == 200, first.text
            instance = FakeSession.instances[-1]
            store.enable("codex", False)
            payload = first.json()
            if protocol == "messages":
                body["messages"] += [{"role": "assistant", "content": payload["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_cw_synthetic", "content": "External result"}]}]
            elif protocol == "responses":
                body["input"] += payload["output"] + [{"type": "function_call_output", "call_id": payload["output"][0]["call_id"], "output": "External result"}]
            else:
                body["messages"] += [payload["choices"][0]["message"], {"role": "tool", "tool_call_id": "toolu_cw_synthetic", "content": "External result"}]
            final = await client.post(endpoint(protocol), json=body)
            assert final.status_code == 200, final.text
            assert "Results received" in final.text
            assert len(FakeSession.instances) == 1 and instance.closed
            assert instance.sent[0]["id"] == "toolu_cw_synthetic"
    asyncio.run(run())


def test_saved_history_stays_on_original_registration(gateway):
    app, store = gateway
    store.route("codex", "agy", "other")
    store.configure_account("codex", {"priority": 1})

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1",
                                     headers={"x-api-key": "client-secret"}) as client:
            first = await client.post("/v1/responses", json={"model": "codex", "input": "私有历史", "store": True})
            assert first.headers["x-cliweave-account"] == "codex"
            store.configure_account("agy", {"priority": 2})
            second = await client.post("/v1/responses", json={"previous_response_id": first.json()["id"],
                "input": "继续", "store": True, "stream": True})
            assert second.headers["x-cliweave-account"] == "codex"
            rows = [json.loads(line[6:]) for line in second.text.splitlines() if line.startswith("data: ")]
            follow = {"previous_response_id": rows[-1]["response"]["id"], "input": "继续"}

            async def rejected():
                before = store.routes()
                result = await client.post("/v1/responses", json=follow)
                assert result.status_code == 409 and result.json()["error"]["type"] == "history_target_unavailable"
                assert len(FakeSession.instances) == 2 and store.routes() == before

            store.enable("codex", False)
            await rejected()
            store.enable("codex", True)
            store.route("codex", "codex", "different-model")
            await rejected()
            store.remove("codex")
            store.add_account("codex", "codex")
            store.route("codex", "codex", "native-fixture")
            await rejected()
            fresh = await client.post("/v1/responses", json={"model": "codex", "input": "独立请求"})
            assert fresh.headers["x-cliweave-account"] == "agy"
    asyncio.run(run())


def test_saved_history_cannot_resume_another_accounts_tool(gateway):
    app, store = gateway
    FakeSession.mode = "tool"
    body = {**request_body("responses", "codex", tools=True), "store": True}

    async def run():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app),
                base_url="http://127.0.0.1", headers={"x-api-key": "client-secret"}) as client:
            async def start():
                data = (await client.post("/v1/responses", json=body)).json()
                return {"previous_response_id": data["id"], "tools": body["tools"], "input": [
                    {"type": "function_call_output", "call_id": data["output"][0]["call_id"], "output": "结果"}]}

            previous = await start()
            assert (await client.post("/v1/responses", json=previous)).status_code == 200
            store.enable("codex", False)
            store.route("codex", "agy", "native-fixture")
            current = await start()  # 模拟另一个后端复用相同的工具 ID。
            assert (await client.post("/v1/responses", json=previous)).status_code == 409
            assert not FakeSession.instances[-1].sent
            assert (await client.post("/v1/responses", json=current)).status_code == 200
    asyncio.run(run())


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_stream_failure_never_emits_success(gateway, protocol):
    app, _ = gateway
    FakeSession.mode = "partial"
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1", headers={"x-api-key": "client-secret"}) as client:
            response = await client.post(endpoint(protocol), json=request_body(protocol, "agy", True))
            assert "First" in response.text
            assert "response.completed" not in response.text
            assert '"finish_reason": "stop"' not in response.text
            assert "error" in response.text
        assert not app.state.sessions
    asyncio.run(run())


def test_management_and_inference_keys_are_separate(gateway):
    app, store = gateway
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            assert (await client.get("/v1/models")).status_code == 401
            assert (await client.get("/v0/management/accounts", headers={"x-api-key": "client-secret"})).status_code == 401
            assert (await client.get("/v1/models", headers={"x-api-key": "management-secret"})).status_code == 401
            headers = {"authorization": "Bearer management-secret"}
            accounts = await client.get("/v0/management/accounts", headers=headers)
            assert len(accounts.json()["data"]) == 3
            response = await client.post("/v0/management/accounts", json={"id": "bad", "provider": "agy", "token": "never-store"}, headers=headers)
            assert response.status_code == 400
            disabled = await client.patch("/v0/management/accounts/agy", json={"enabled": False}, headers=headers)
            assert disabled.status_code == 200 and not store.account("agy").enabled
            unknown = await client.post("/v1/responses", json={"model": "missing", "input": "hi"}, headers={"x-api-key": "client-secret"})
            assert unknown.status_code == 404
            invalid = await client.post("/v1/responses", json={"model": "claude", "input": "hi", "previous_response_id": "stale"}, headers={"x-api-key": "client-secret"})
            assert invalid.status_code == 409
            assert invalid.json()["error"]["type"] == "invalid_previous_response"
        assert not FakeSession.instances
    asyncio.run(run())


def test_custom_tool_adapter_and_unsupported_inputs():
    result, custom = normalize({"model": "x", "input": [{"type": "custom_tool_call", "name": "patch", "call_id": "id", "input": "raw patch"},
        {"type": "custom_tool_call_output", "call_id": "id", "output": "ok"}], "tools": [{"type": "custom", "name": "patch"}]}, "responses")
    assert result["messages"][0]["content"][0]["input"] == {"input": "raw patch"}
    assert custom == {"patch": "custom"}
    with pytest.raises(ProtocolError):
        normalize({"model": "x", "input": [{"role": "user", "content": [{"type": "input_image", "image_url": "data:..."}]}]}, "responses")
