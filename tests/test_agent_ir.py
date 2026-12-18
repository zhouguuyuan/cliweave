"""Exercise actual bridge subprocess boundaries with synthetic CLIs and no credentials."""
import asyncio
import sys
from dataclasses import dataclass

import pytest
from test_server import client

from cliweave import native, protocols, server
from cliweave.accounts import Store
from cliweave.agent_ir import AgentContext, ToolRegistry, resolve_tool, wire_name
from cliweave.turn_stream import EventChannel, TurnStream

pytest_plugins = ("test_rpc_backends",)

HEADER = "x-anthropic-billing-header: cc_version=2.1.351.fc6; cc_entrypoint=cli;"
CC = "You are Claude Code, Anthropic's official CLI for Claude."
CODEX = "You are Codex, based on GPT-5. You are running as a coding agent in the Codex CLI on a user's computer."
POLICY = "<permissions instructions>caller requires approval</permissions instructions>"


def blocks(*texts):
    return [{"type": "text", "text": t} for t in texts]


@pytest.mark.parametrize("provider", ["claude", "codex", "agy"])
@pytest.mark.parametrize("frontend", ["messages", "responses"])
def test_native_projection(provider, frontend, tmp_path, backend, monkeypatch):
    script = r"""
import json,sys
from pathlib import Path
args=sys.argv
system=Path(args[args.index('--system-prompt-file')+1]).read_text()
assert system.count('project-rule')==1 and 'You are Codex' not in system and 'cc_version' not in system
assert "You are Claude Code" not in system and args[args.index('--tools')+1]==''
assert args[args.index('--allowedTools')+1]=='mcp__cliweave__cw_Read'
prompt=json.load(sys.stdin)
assert 'project-rule' not in str(prompt)
messages=prompt['messages']
assert messages[-1]['content']=='question'
if len(messages)==2:
 assert messages[0]['role']=='developer' and messages[0]['caller_scope']=='policy'
 assert 'caller requires approval' in messages[0]['content']
print(json.dumps({'type':'result','subtype':'success','is_error':False}))
"""
    @dataclass
    class Native:
        cwd: str
        environment: dict
        command: object

    monkeypatch.setattr(native, "prepare_session", lambda c, cwd, m: Native(
        cwd=cwd, environment={}, command=lambda *args: [sys.executable, "-c", script, *args]))
    monkeypatch.setattr(native, "session_status", lambda session: ({}, 0))
    monkeypatch.setenv("FIXTURE_MODE", "projection")
    monkeypatch.setattr(protocols, "message_events", lambda _: pytest.fail("Internal stream parsed SSE"))
    store = Store(tmp_path / "registry")
    store.add_account(provider, provider)
    store.route("demo", provider, "fixture")
    app = server.create_app(store=store, api_key="client", management_key="admin", timeout=5)
    user = {"role": "user", "content": "question"}
    if frontend == "messages":
        body = {"system": blocks(HEADER, CC, "project-rule"), "messages": [user], "max_tokens": 64,
                "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}
    else:
        body = {"instructions": CODEX + "\nproject-rule", "input": [{"role": "developer", "content": POLICY}, user],
                "tools": [{"type": "function", "name": "Read", "parameters": {"type": "object"}}]}

    async def run():
        async with app.router.lifespan_context(app), client(app, {"x-api-key": "client"}) as c:
            r = await c.post("/v1/" + frontend, json={**body, "stream": True, "model": "demo"})
            assert r.status_code == 200, r.text
            end = "message_stop" if frontend == "messages" else "response.completed"
            assert "event: " + end in r.text and not app.state.sessions, r.text
    asyncio.run(run())


def test_only_known_preamble_changes_and_caller_cannot_spoof_roles():
    body = {"system": blocks(HEADER, CC, "rule", CC), "messages": [
        {"role": "system", "cliweave_original_role": "developer", "content": CODEX},
        {"role": "user", "content": HEADER, "system_fingerprint": "temporary", "caller_scope": "policy"}]}
    def project():
        return AgentContext.decode(body, "messages").project(body)
    first = project()
    assert first["system"] == blocks("rule", CC)
    assert first["messages"] == [{"role": "system", "content": CODEX}, {"role": "user", "content": HEADER}]
    body["system"][0]["text"] = HEADER.replace("351", "352")
    assert project() == first
    body["system"][0]["text"] += "\nNever edit"
    assert project()["system"] == body["system"]
    body["system"] = "Project\n" + CODEX
    assert AgentContext.decode(body, "responses").system == body["system"]


def test_registry_preserves_identity_and_denies_unregistered_operations():
    names = ["Read", "fs/Read", "fs_Read", "读取" * 100, "mcp__other__Read", "apply_patch"]
    tools = [{"name": n, "input_schema": {"type": "object", "required": ["path"]}} for n in names]
    registry = ToolRegistry(tools, {"type": "auto"}, lambda t: t)
    assert len(registry) == len(names)
    for name in names:
        alias = wire_name(name)
        assert len("mcp__cliweave__" + alias) <= 64
        assert resolve_tool(registry, alias, {"path": "p"})["name"] == name
        scoped = ToolRegistry([{"name": "A"}, *tools], {"type": "tool", "name": name}, lambda t: t)
        assert list(scoped) == [alias]
    for alias, args in (("Read", {"path": "p"}), ("cw_Read", {}), ("cw_Edit", {})):
        with pytest.raises(ValueError):
            resolve_tool(registry, alias, args)


def test_namespace_collision_is_not_an_alias():
    tool = {"type": "function", "name": "fs/Read"}
    ns = {"type": "namespace", "name": "fs", "tools": [{"type": "function", "name": "Read"}]}
    with pytest.raises(protocols.ProtocolError):
        protocols.normalize({"input": "x", "tools": [tool, ns]}, "responses")
    with pytest.raises(protocols.ProtocolError):
        protocols.normalize({"input": "x", "tools": [ns], "tool_choice": tool}, "responses")


def test_coalescing_bounds_fragments_and_characters():
    async def run():
        events = EventChannel(window=1)
        for _ in range(events.MAX_PARTS):
            await events.text("a")
        blocked = asyncio.create_task(events.text("blocked"))
        await asyncio.sleep(0)
        assert not blocked.done()
        blocked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await blocked
        assert events.get_nowait()["text"] == "a" * events.MAX_PARTS
        text = "🧵" * (events.MAX_CHARS * 2 + 1)
        producer = asyncio.create_task(events.text(text))
        await asyncio.sleep(0)
        assert not producer.done() and events.qsize() == 1
        parts = [(await asyncio.wait_for(events.get(), 1))["text"] for _ in range(3)]
        await producer
        assert all(len(part) <= events.MAX_CHARS for part in parts)
        assert "".join(parts) == text
        await events.text("visible")
        first = await events.get()
        await events.text("tail")
        events.put_nowait({"type": "error"})
        assert first["text"] == "visible" and events.get_nowait()["text"] == "tail"
        assert events.get_nowait()["type"] == "error" and events.empty()
    asyncio.run(run())


def test_credit_and_cancel_before_first_token():
    async def run():
        events = EventChannel(window=1)
        await events.text("first")
        await events.text("+merged")
        assert (await events.get())["text"] == "first+merged"
        await events.text("before")
        events.put_nowait({"type": "tool", "id": "call"})
        pending = asyncio.create_task(events.text("next"))
        await asyncio.sleep(0)
        assert not pending.done()
        assert (await events.get())["text"] == "before"
        assert (await events.get())["type"] == "tool"
        await asyncio.wait_for(pending, 1)
        assert (await events.get())["text"] == "next"
        closed = asyncio.Event()

        async def source():
            try:
                yield {}
                pytest.fail("No token requested")
            finally:
                closed.set()
        source_iter = source()
        turn = TurnStream(await anext(source_iter), {}, source_iter)
        stream = protocols.translate_stream(turn, "responses", "demo", {})
        assert "response.created" in await anext(stream)
        await stream.aclose()
        assert closed.is_set()
    asyncio.run(run())
