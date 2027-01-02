"""Standalone Messages protocol/lifecycle tests without real upstream calls."""
import asyncio
from types import SimpleNamespace
from typing import ClassVar

import httpx
import pytest

from cliweave import server


class FakeSession:
    instances: ClassVar[list] = []
    mode = "text"

    def __init__(self, target, timeout=600):
        self.spec = SimpleNamespace(timeout=timeout)
        self.target, self.lock, self.pending = target, asyncio.Lock(), set()
        self.timer, self.served_model, self.tool_seen = None, "synthetic-served", False
        self.closed, self.sent = False, []
        self.queue = asyncio.Queue()
        self.instances.append(self)

    async def start(self, body):
        self.started = body
        self.tools, self.choice = body.get("tools", []), body.get("tool_choice", {"type": "auto"})
        if self.mode in {"quota", "auth"}:
            return {"type": "error", "safe_fallback": self.mode == "quota", "error": {"code": self.mode, "message": "Synthetic denial"}}
        if self.mode == "tool":
            await self.queue.put({"type": "tool", "id": "toolu_cw_synthetic", "name": "Read", "input": {"path": "file"}})
        else:
            for text in ("First", "Second"):
                await self.queue.put({"type": "text", "text": text})
            await self.queue.put({"type": "error", "error": {"code": "broken"}} if self.mode == "partial" else self.done())
        return {"type": "ready"}

    @staticmethod
    def done():
        return {"type": "done", "status": "success", "native_exit_code": 0, "usage": {"input_tokens": 7, "output_tokens": 3}}

    def exit_code(self):
        return 0 if self.closed else None

    async def prefetch(self):
        return {"type": "ready"}

    def continuation(self, body):
        self.continued = body

    async def send(self, command):
        self.sent.append(command)
        await self.queue.put({"type": "text", "text": "Results received"})
        await self.queue.put(self.done())

    async def event(self, deadline):
        return await self.queue.get()

    async def wait_runner(self, timeout):
        pass

    def completed(self, event):
        return event == self.done()

    async def close(self):
        self.closed = True
        if self.timer:
            self.timer.cancel()


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    FakeSession.instances, FakeSession.mode = [], "text"
    monkeypatch.setattr(server, "ClaudeBridgeSession", FakeSession)
    yield
    # Keep this imported fixture from leaking a tool-mode fake into other test modules.
    FakeSession.instances, FakeSession.mode = [], "text"


def body(stream=False):
    return {"model": "official-alias", "max_tokens": 64, "stream": stream,
            "messages": [{"role": "user", "content": "Test"}]}


def client(app, headers=None):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=headers)


def test_native_usage_details_only_report_known_subsets():
    base = {'input_tokens': 1, 'output_tokens': 7, 'cache_creation_input_tokens': 10}
    hour, short = 'ephemeral_1h_input_tokens', 'ephemeral_5m_input_tokens'
    for split in ({hour: 0, short: 10}, {hour: 3}, {hour: 10, short: 0}):
        assert server._usage({**base, 'cache_creation': {**split, 'private': 'omit'},
                              'output_tokens_details': {'thinking_tokens': 0, 'private': 'omit'}}) == {
            **base, 'cache_creation': split, 'output_tokens_details': {'thinking_tokens': 0}}
    for split, thinking in ((None, None), ({hour: True}, False), ({hour: 11}, 8),
                            ({hour: -1}, -1), ({hour: 3, short: 8}, '1'), ({hour: 3, short: 2}, 1.5)):
        assert server._usage({**base, 'cache_creation': split,
                              'output_tokens_details': {'thinking_tokens': thinking}}) == base


def test_plain_and_streaming_text():
    async def run():
        app = server.create_app()
        async with client(app) as c:
            plain = await c.post("/v1/messages", json=body())
            assert plain.status_code == 200
            assert plain.json()["content"] == [{"type": "text", "text": "FirstSecond"}]
            assert plain.json()["usage"] == {"input_tokens": 7, "output_tokens": 3}
            assert plain.headers["x-cliweave-model"] == "synthetic-served"
            stream = await c.post("/v1/messages", json=body(True))
            assert stream.text.count('"type": "text_delta"') == 2
            assert "event: message_stop" in stream.text
        assert not app.state.sessions and all(s.closed for s in FakeSession.instances)
    asyncio.run(run())


def tool_body():
    request = body()
    request["tools"] = [{"name": "Read", "input_schema": {"type": "object"}}]
    return request


def test_schema_memo_is_per_app_and_never_caches_errors(monkeypatch):
    original = server.Draft202012Validator.check_schema
    calls = []

    def check(schema):
        calls.append(schema)
        original(schema)

    monkeypatch.setattr(server.Draft202012Validator, "check_schema", staticmethod(check))

    async def run():
        async with client(server.create_app()) as c:
            request = tool_body()
            for _ in range(2):
                assert (await c.post("/v1/messages", json=request)).status_code == 200
            assert len(calls) == 1
            request["tools"][0]["input_schema"]["type"] = 42
            for _ in range(2):
                assert (await c.post("/v1/messages", json=request)).status_code == 400
            assert len(calls) == 3
            changed = {**tool_body(), "tool_choice": {"type": "tool", "name": "missing"}}
            assert (await c.post("/v1/messages", json=changed)).status_code == 400
            assert len(FakeSession.instances) == 2
        async with client(server.create_app()) as c:
            assert (await c.post("/v1/messages", json=tool_body())).status_code == 200
        assert len(calls) == 4

    asyncio.run(run())


def continued(request, payload):
    return {**request, "messages": request["messages"] + [
        {"role": "assistant", "content": payload["content"]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_cw_synthetic", "content": "From frontend"}]}]}


def test_tool_continues_same_session_and_scope():
    async def run():
        FakeSession.mode = "tool"
        app = server.create_app()
        async with app.router.lifespan_context(app), client(app, {"x-session-id": "same"}) as c:
            request = tool_body()
            first = await c.post("/v1/messages", json=request)
            assert first.json()["stop_reason"] == "tool_use"
            session = FakeSession.instances[0]
            assert not session.closed
            follow = continued(request, first.json())
            denied = await c.post("/v1/messages", json=follow, headers={"x-session-id": "other"})
            assert denied.status_code == 409 and not session.sent
            last = await c.post("/v1/messages", json=follow)
            assert last.status_code == 200 and last.json()["stop_reason"] == "end_turn"
            assert len(FakeSession.instances) == 1 and session.sent[0]["content"][0]["text"] == "From frontend"
            assert session.closed
    asyncio.run(run())


def test_tool_continuation_accepts_equivalent_native_session_identity():
    async def run():
        FakeSession.mode = "tool"
        app = server.create_app()
        async with app.router.lifespan_context(app), client(app, {"x-claude-code-session-id": "native"}) as c:
            request = tool_body()
            first = await c.post("/v1/messages", json=request)
            assert first.json()["stop_reason"] == "tool_use"
            follow = continued(request, first.json())
            last = await c.post("/v1/messages", json=follow)
            assert last.status_code == 200 and last.json()["stop_reason"] == "end_turn"
            assert len(FakeSession.instances) == 1
    asyncio.run(run())


def test_default_session_limit_supports_concurrent_sessions():
    async def run():
        FakeSession.mode = "tool"
        app = server.create_app()
        async with app.router.lifespan_context(app), client(app) as c:
            for index in range(5):
                response = await c.post("/v1/messages", json=tool_body(), headers={"x-session-id": f"session-{index}"})
                assert response.status_code == 200
            assert len(app.state.sessions) == 5
    asyncio.run(run())


def test_lost_bridge_tool_round_recovers_with_tools_and_history():
    async def run():
        FakeSession.mode = "tool"
        app = server.create_app()
        async with app.router.lifespan_context(app), client(app) as c:
            request = tool_body()
            first = await c.post("/v1/messages", json=request)
            assert first.status_code == 200
            old = FakeSession.instances[0]
            if old.timer:
                old.timer.cancel()
            await old.close()
            app.state.sessions.clear()
            follow = continued(request, first.json())
            recovered = await c.post("/v1/messages", json=follow)
            assert recovered.status_code == 200, recovered.text
            assert len(FakeSession.instances) == 2
            new = FakeSession.instances[1]
            assert new.started["tools"] == request["tools"]
            assert new.started["messages"] == follow["messages"]
            assert any(block.get("type") == "tool_result"
                       for message in new.started["messages"] if isinstance(message.get("content"), list)
                       for block in message["content"] if isinstance(block, dict))
    asyncio.run(run())


@pytest.mark.parametrize("limited,expected", [(False, "claude"), (True, "codex")])
def test_lost_bridge_tool_round_keeps_eligible_provider_or_rebinds(tmp_path, monkeypatch, limited, expected):
    from cliweave.accounts import Store
    import cliweave.codex_bridge as codex_bridge

    FakeSession.instances, FakeSession.mode = [], "tool"
    monkeypatch.setattr(server, "ClaudeBridgeSession", FakeSession)
    monkeypatch.setattr(codex_bridge, "CodexBridgeSession", FakeSession)
    (tmp_path / "claude-account").mkdir()
    (tmp_path / "codex-account").mkdir()
    store = Store(tmp_path / "state")
    store.add_account("claude-account", "claude", str(tmp_path / "claude-account"))
    store.add_account("codex-account", "codex", str(tmp_path / "codex-account"))
    store.route("native-pool", "claude-account", "claude-opus-5-6")
    store.route("native-pool", "codex-account", "gpt-6.3-astra")
    app = server.create_app(store=store, api_key="client", management_key="admin")

    async def run():
        async with app.router.lifespan_context(app), client(
                app, {"Authorization": "Bearer client", "x-session-id": "same"}) as c:
            request = {**tool_body(), "model": "native-pool"}
            first = await c.post("/v1/messages", json=request)
            assert first.status_code == 200, first.text
            old = FakeSession.instances[0]
            assert old.target.account.provider == "claude"
            if old.timer:
                old.timer.cancel()
            await old.close()
            app.state.sessions.clear()
            if limited:
                store.note_result(old.target, error={"error": {"code": "rate_limit"}})
            follow = continued(request, first.json())
            recovered = await c.post("/v1/messages", json=follow)
            assert recovered.status_code == 200, recovered.text
            assert len(FakeSession.instances) == 2
            new = FakeSession.instances[1]
            assert new.target.account.provider == expected
            assert new.started["tools"] == request["tools"]
            assert new.started["messages"] == follow["messages"]
    asyncio.run(run())


def test_recovery_does_not_block_unrelated_pending_ids_in_the_same_scope():
    async def run():
        FakeSession.mode = "tool"
        app = server.create_app()
        async with app.router.lifespan_context(app), client(app) as c:
            request = tool_body()
            first = await c.post("/v1/messages", json=request)
            main = FakeSession.instances[0]
            follow = continued(request, first.json())
            follow["messages"][-2]["content"][0]["id"] = "toolu_cw_other"
            follow["messages"][-1]["content"][0]["tool_use_id"] = "toolu_cw_other"
            FakeSession.mode = "text"
            recovered = await c.post("/v1/messages", json=follow)
            assert recovered.status_code == 200, recovered.text
            assert not main.sent and not main.closed and main.pending == {"toolu_cw_synthetic"}
            assert FakeSession.instances[1].started == follow
    asyncio.run(run())


@pytest.mark.parametrize("change", ["catalog", "continue", "recover"])
def test_results_are_reserved_until_response_even_across_process_replacement(monkeypatch, change):
    async def run():
        entered, resume = asyncio.Event(), asyncio.Event()
        FakeSession.mode = "tool"
        app = server.create_app(max_sessions=2)
        async with app.router.lifespan_context(app), client(app) as c:
            request = tool_body()
            first = await c.post("/v1/messages", json=request)
            old = FakeSession.instances[0]
            follow = continued(request, first.json())
            if change == "catalog":
                follow["tool_choice"] = {"type": "none"}
                method = "close"
            elif change == "recover":
                await old.close()
                app.state.sessions.clear()
                method = "start"
            else:
                method = "prefetch"
            original = getattr(FakeSession, method)

            async def paused(self, *args):
                if not entered.is_set():
                    entered.set()
                    await resume.wait()
                return await original(self, *args)

            monkeypatch.setattr(FakeSession, method, paused)
            FakeSession.mode = "text"
            task = asyncio.create_task(c.post("/v1/messages", json=follow))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                duplicate = await c.post("/v1/messages", json=follow)
                assert duplicate.status_code == 409 and duplicate.json()["error"]["type"] == "native_session_busy"
                other = await c.post("/v1/messages", json=follow, headers={"x-session-id": "other"})
                assert other.status_code == 409 and other.json()["error"]["type"] == "invalid_tool_result"
                assert (await c.post("/v1/messages", json=body())).status_code == 200
            finally:
                resume.set()
                response = await task
            assert response.status_code == 200, response.text
            assert len(old.sent) == int(change == "continue") and not app.state.sessions
    asyncio.run(run())


def test_invalid_pair_cannot_replace_a_live_catalog():
    async def run():
        FakeSession.mode = "tool"
        app = server.create_app()
        async with app.router.lifespan_context(app), client(app) as c:
            request = tool_body()
            first = await c.post("/v1/messages", json=request)
            old = FakeSession.instances[0]
            follow = continued(request, first.json())
            follow["tool_choice"] = {"type": "any"}
            calls = follow["messages"][-2]["content"]
            calls.append(calls[0])
            response = await c.post("/v1/messages", json=follow)
            assert response.status_code == 409 and not old.closed and not old.sent
            assert len(FakeSession.instances) == 1
    asyncio.run(run())


def test_continuation_accepts_appended_system_context():
    async def run():
        FakeSession.mode = "tool"
        app = server.create_app()
        async with app.router.lifespan_context(app), client(app) as c:
            request = tool_body()
            request["messages"].insert(0, {"role": "system", "content": [{"type": "text", "text": "policy"}]})
            first = await c.post("/v1/messages", json=request)
            assert first.status_code == 200
            session = FakeSession.instances[0]
            follow = continued(request, first.json())
            follow["messages"].append(
                {"role": "system", "content": [{"type": "text", "text": "PreToolUse:Bash hook additional context: test"}]})
            last = await c.post("/v1/messages", json=follow)
            assert last.status_code == 200 and len(session.sent) == 1
    asyncio.run(run())


def test_changed_historical_system_context_reaches_tool_continuation(monkeypatch):
    from cliweave.bridge import ClaudeBridgeSession

    class Forwarding(FakeSession):
        mode = "tool"
        instances = []
        continuation = ClaudeBridgeSession.continuation

        async def send(self, command):
            future = asyncio.get_running_loop().create_future()
            self._waiters = {command["id"]: future}
            await ClaudeBridgeSession.send(self, command)
            self.delivered = await future
            await super().send(command)

    monkeypatch.setattr(server, "ClaudeBridgeSession", Forwarding)

    async def run():
        app = server.create_app()
        async with app.router.lifespan_context(app), client(app) as c:
            request = tool_body()
            request["messages"].insert(0, {"role": "system", "content": "initial inline policy"})
            first = await c.post("/v1/messages", json=request)
            assert first.status_code == 200
            follow = continued(request, first.json())
            follow["messages"][0] = {"role": "system", "content": "changed inline policy"}
            response = await c.post("/v1/messages", json=follow)
            assert response.status_code == 200, response.text
            delivered = Forwarding.instances[0].delivered
            assert any("changed inline policy" in block.get("text", "") for block in delivered["content"])
    asyncio.run(run())


def test_continuation_rejects_process_control_changes():
    async def rejected(mutate):
        FakeSession.mode = "tool"
        FakeSession.instances.clear()
        app = server.create_app()
        async with client(app) as c:
            request = tool_body()
            request["messages"].insert(0, {"role": "system", "content": [{"type": "text", "text": "policy"}]})
            first = await c.post("/v1/messages", json=request)
            session = FakeSession.instances[0]
            follow = continued(request, first.json())
            follow["messages"].append(
                {"role": "system", "content": [{"type": "text", "text": "PreToolUse:Bash hook additional context: test"}]})
            mutate(follow)
            response = await c.post("/v1/messages", json=follow)
            assert response.status_code == 400 and not session.sent

    async def run():
        def changed_system(request):
            request["system"] = "changed"

        def changed_max_tokens(request):
            request["max_tokens"] = 128

        def changed_effort(request):
            request["output_config"] = {"effort": "high"}

        for mutate in (changed_system, changed_max_tokens, changed_effort):
            await rejected(mutate)

    asyncio.run(run())


@pytest.mark.parametrize("mode,status", [("quota", 429), ("auth", 502)])
def test_explicit_limit_is_429_but_auth_is_not(mode, status):
    async def run():
        FakeSession.mode = mode
        app = server.create_app()
        async with client(app) as c:
            response = await c.post("/v1/messages", json=body())
            assert response.status_code == status
            assert not app.state.sessions and FakeSession.instances[0].closed
            assert len(FakeSession.instances) == 1
    asyncio.run(run())


def test_partial_stream_fails_without_success_or_replay():
    async def run():
        FakeSession.mode = "partial"
        app = server.create_app()
        async with client(app) as c:
            response = await c.post("/v1/messages", json=body(True))
            assert "First" in response.text and "event: error" in response.text
            assert "event: message_stop" not in response.text
            assert len(FakeSession.instances) == 1 and not app.state.sessions
    asyncio.run(run())


@pytest.mark.parametrize("change", [
    {"max_tokens": True}, {"stream": "yes"}, {"messages": []}, {"messages": [{"role": "bad", "content": "x"}]},
    {"tools": [{"name": "Search", "type": "web_search_20260318"}]},
    {"tools": [{"name": "Read", "input_schema": {"type": 123}}]}, {"metadata": {"user_id": []}},
    {"tool_choice": {"type": "tool", "name": "unknown"}},
])
def test_invalid_request_does_not_start(change):
    async def run():
        async with client(server.create_app()) as c:
            response = await c.post("/v1/messages", json={**body(), **change})
            assert response.status_code == 400
            assert not FakeSession.instances
    asyncio.run(run())


def test_capacity_shutdown_and_lost_tool_recovers_without_replay():
    async def run():
        FakeSession.mode = "tool"
        app = server.create_app(max_sessions=1)
        async with app.router.lifespan_context(app), client(app) as c:
            first = await c.post("/v1/messages", json=tool_body())
            denied = await c.post("/v1/messages", json=body())
            assert denied.status_code == 503 and len(FakeSession.instances) == 1
            follow = continued(tool_body(), first.json())
        assert FakeSession.instances[0].closed and not app.state.sessions
        async with client(app) as c:
            lost = await c.post("/v1/messages", json=follow)
            assert lost.status_code == 200, lost.text
            assert len(FakeSession.instances) == 2
            assert FakeSession.instances[1].started["messages"] == follow["messages"]
    asyncio.run(run())


@pytest.mark.parametrize('path,fields', [
    ('/v1/messages', {'tool_choice': {'type': 'any'}}),
    ('/v1/chat/completions', {'tool_choice': 'required'}),
    ('/v1/responses', {'tool_choice': 'required', 'input': '测试'}),
])
def test_required_but_empty_catalog_never_starts_a_model(path, fields):
    async def run():
        data = body() if path != '/v1/responses' else {'model': 'official-alias'}
        async with client(server.create_app()) as c:
            response = await c.post(path, json={**data, **fields})
            assert response.status_code == 400 and not FakeSession.instances
    asyncio.run(run())


def test_required_tool_is_checked_again_on_continuation():
    async def run():
        FakeSession.mode = "tool"
        app = server.create_app()
        async with client(app) as c:
            request = tool_body()
            request["tool_choice"] = {"type": "any"}
            first = await c.post("/v1/messages", json=request)
            last = await c.post("/v1/messages", json=continued(request, first.json()))
            assert last.status_code == 502 and not app.state.sessions
    asyncio.run(run())


def test_idle_session_is_reclaimed():
    async def run():
        FakeSession.mode = "tool"
        app = server.create_app(timeout=1)
        async with client(app) as c:
            await c.post("/v1/messages", json=tool_body())
            await asyncio.sleep(1.1)
            assert FakeSession.instances[0].closed and not app.state.sessions
    asyncio.run(run())


def test_oversize_stream_stops_before_model():
    async def run():
        async def chunks():
            for _ in range(9):
                yield b"x" * (1024 * 1024)
        async with client(server.create_app()) as c:
            response = await c.post("/v1/messages", content=chunks())
            assert response.status_code == 413 and not FakeSession.instances
    asyncio.run(run())
