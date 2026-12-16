"""Read-only side questions copying tool history must not consume, wake, or remove the main session."""
import asyncio
from copy import deepcopy

import httpx
import pytest
from test_interoperability import endpoint, request_body
from test_server import FakeSession

from cliweave import server
from cliweave.accounts import Store

pytest_plugins = ("test_rpc_backends",)


def follow(protocol, body, result, question=False, merged=False):
    value = deepcopy(body)
    if protocol == "messages":
        value["messages"] += [{"role": "assistant", "content": result["content"]}, {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": result["content"][0]["id"], "content": "External result"}]}]
    elif protocol == "responses":
        value["input"] += result["output"] + [{"type": "function_call_output", "call_id": result["output"][0]["call_id"], "output": "External result"}]
    else:
        value["messages"] += [result["choices"][0]["message"], {"role": "tool", "tool_call_id": result["choices"][0]["message"]["tool_calls"][0]["id"], "content": "External result"}]
    if question:
        key = "input" if protocol == "responses" else "messages"
        block = {"type": "input_text" if protocol == "responses" else "text", "text": "New read-only question"}
        if merged:
            value[key][-1]["content"].append(block)
        else:
            value[key].append({"role": "user", "content": [block]})
    return value


@pytest.mark.parametrize("protocol,merged", [("messages", False), ("messages", True), ("responses", False), ("chat", False)])
@pytest.mark.parametrize("empty_tools", [True, False])
@pytest.mark.parametrize("locked", [False, True])
def test_snapshot_does_not_touch_main_session(monkeypatch, protocol, merged, empty_tools, locked):
    FakeSession.instances, FakeSession.mode = [], "tool"
    monkeypatch.setattr(server, "ClaudeBridgeSession", FakeSession)
    async def run():
        app = server.create_app()
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1", headers={"x-session-id": "shared"}) as c:
            body = request_body(protocol, "alias", tools=True)
            first = (await c.post(endpoint(protocol), json=body)).json()
            main = FakeSession.instances[0]
            pending = set(main.pending)
            if locked:
                await main.lock.acquire()
            side = follow(protocol, body, first, True, merged=merged)
            if empty_tools:
                side["tools"] = []
            else:
                side["tool_choice"] = {"type": "none"} if protocol == "messages" else "none"
            FakeSession.mode = "text"
            response = await c.post(endpoint(protocol), json=side)
            assert response.status_code == 200, response.text
            assert main.pending == pending and main.sent == [] and not main.closed
            assert main.lock.locked() is locked
            if locked:
                main.lock.release()
            final = await c.post(endpoint(protocol), json=follow(protocol, body, first))
            assert final.status_code == 200, final.text
            assert len(main.sent) == 1 and main.closed and not app.state.sessions
    asyncio.run(run())


@pytest.mark.parametrize("merged", [False, True])
@pytest.mark.parametrize("empty_tools", [True, False])
def test_real_codex_waiter_survives_snapshot(tmp_path, monkeypatch, backend, empty_tools, merged):
    monkeypatch.setenv("FIXTURE_MODE", "tool")
    store = Store(tmp_path / "state")
    store.add_account("a", "codex")
    store.route("alias", "a", "fixture")
    async def run():
        app = server.create_app(store=store, api_key="client", management_key="admin")
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1", headers={"x-api-key": "client"}) as c:
            body = request_body("messages", "alias", tools=True)
            first = (await c.post("/v1/messages", json=body)).json()
            main = next(iter(app.state.sessions.values()))[0]
            pid, waiting = main.process.pid, set(main._waiters)
            side = follow("messages", body, first, True, merged=merged)
            if empty_tools:
                side["tools"] = []
            else:
                side["tool_choice"] = {"type": "none"}
            monkeypatch.setenv("FIXTURE_MODE", "text")
            response = await c.post("/v1/messages", json=side)
            assert response.status_code == 200, response.text
            assert main.process.pid == pid and main.process.returncode is None
            assert set(main._waiters) == waiting and all(not f.done() for f in main._waiters.values())
            final = await c.post("/v1/messages", json=follow("messages", body, first))
            assert final.status_code == 200, final.text
            assert main.process.returncode is not None and not app.state.sessions
    asyncio.run(run())
