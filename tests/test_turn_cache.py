"""Real stdio processes with synthetic usage; no native account or network access."""
import asyncio
import json
import os
from contextlib import asynccontextmanager

import pytest
from test_rpc_backends import FakeCodex
from test_server import client

from cliweave import server
from cliweave.accounts import Store

SCRIPT = r'''
import json,os,sys
def emit(**kw):
    print(json.dumps(kw), flush=True)
n = 0
for line in sys.stdin:
    row = json.loads(line)
    method = row.get("method")
    params = row.get("params", {})
    if method == "initialized": continue
    result = {}
    if method == "account/read":
        result = {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": True}
    elif method == "thread/start":
        assert not n and params["ephemeral"]
        result = {"model": params["model"], "thread": {"id": str(os.getpid())}}
        tools = params["dynamicTools"]
    elif method == "turn/start":
        n += 1
        text = params["input"][0]["text"]
        assert params["threadId"] == str(os.getpid())
        if n > 1:
            assert "LONG" not in text and "previous-output" not in text
        with open(os.environ["MEASURE"], "a") as out:
            print(os.getpid(), n, len(text.encode()), file=out)
        emit(id=row["id"], result={"turn": {"id": str(n)}})
        if "fail-next" in text:
            sys.exit(1)
        if "stale-turn" in text:
            emit(method="turn/completed", params={"turn":{"status":"completed","id":"1"}})
            continue
        if "pause" in text:
            import time
            time.sleep(0.1)
        if tools and n == 1 and 'text-only' not in text:
            args = {"query":{"a":1,"b":[2,3]}} if "nested-call" in text else {}
            emit(id="tool", method="item/tool/call", params={"tool":"cw_T","arguments":args})
            continue
    if method != "turn/start" and row.get("id") != "tool":
        emit(id=row["id"], result=result)
        continue
    emit(method="thread/tokenUsage/updated", params={"tokenUsage":{"total":{
        "inputTokens": n * 100, "cachedInputTokens": (n-1) * 90, "outputTokens": n * 3}}})
    emit(method="item/agentMessage/delta", params={"delta":"previous-output"})
    emit(method="turn/completed", params={"turn":{"status":"completed","id":str(n)}})
'''

HEADERS = {"x-api-key": "client", "x-session-id": "one", "x-cliweave-thread-reuse": "1"}


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    script = tmp_path / "native.py"
    script.write_text(SCRIPT)
    log = tmp_path / "sizes"
    monkeypatch.setenv("MEASURE", str(log))
    monkeypatch.setenv("FIXTURE_MODE", "warm")
    monkeypatch.setattr("cliweave.codex_bridge.prepare_codex_session",
                        lambda c, cwd, m: FakeCodex(cwd, str(script), dict(os.environ)))
    store = Store(tmp_path)
    store.add_account("a", "codex")
    store.route("m", "a", "fixture")

    @asynccontextmanager
    async def run(**kw):
        app = server.create_app(store=store, api_key="client", management_key="admin", **kw)
        async with app.router.lifespan_context(app), client(app, HEADERS) as c:
            yield c, app, lambda: [list(map(int, row.split())) for row in log.read_text().splitlines()]
        assert not app.state.sessions and not app.state.idle_threads
    return run


def test_long_tool_chain_then_text_turn_and_stream(gateway):
    async def run():
        async with gateway(max_sessions=1) as (c, app, sizes):
            history = [{"role": "user", "content": "LONG" * 25000}]
            header = "x-anthropic-billing-header: cc_version=2.1.351.{}; cc_entrypoint=cli; cch={};\nKeep permissions"
            data = {"model": "m", "max_tokens": 200, "messages": history, "system": header.format("123", "aa123"),
                    "tools": [{"name": "T", "input_schema": {"type": "object"}}]}
            first = await c.post("/v1/messages", json=data)
            assert first.headers["x-cliweave-thread"] == "fresh"
            call = first.json()["content"][0]
            history.extend([{"role": "assistant", "content": [call]}, {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": call["id"], "content": "result"}]}])
            data["system"] = header.format("456", "bb456")
            reply = await c.post("/v1/messages", json=data)
            assert reply.headers["x-cliweave-thread"] == "continued"
            data["system"] = header.format("789", "cc789")
            for stream in (True, False):
                history.extend([{"role": "assistant", "content": "previous-output"}, {"role": "user", "content": "next"}])
                if stream:
                    history.append({"role": "system", "content": "new hook reminder"})
                res = await c.post("/v1/messages", json={**data, "stream": stream})
                assert res.status_code == 200 and res.headers["x-cliweave-thread"] == "reused", res.text
                assert "previous-output" in res.text
            assert res.json()["usage"] == {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 3}
            rows = sizes()
            assert len(rows) == 3 and len({p for p, _, _ in rows}) == 1
            assert rows[0][2] > 100000 and max(row[2] for row in rows[1:]) < 300
            stats = next(r for r in app.state.store.statistics() if r["outcome"] == "success")
            assert (stats["cache_known_count"], stats["cache_measured_input_tokens"], stats["cache_read_input_tokens"]) == (3, 300, 180)
            report = (await c.get('/v0/management/usage', headers={'x-api-key': 'admin'})).json()['codex_turns']
            assert report['fresh/full'] == {'completed': 1, 'measured': 1, 'input_tokens': 100,
                'cached_input_tokens': 0, 'output_tokens': 3, 'tool_calls': 1, 'search_calls': 0}
            assert report['reused/full'] == {'completed': 2, 'measured': 2, 'input_tokens': 200,
                'cached_input_tokens': 180, 'output_tokens': 6, 'tool_calls': 0, 'search_calls': 0}
            print("turn/start bytes:", [row[2] for row in rows])
    asyncio.run(run())


@pytest.mark.parametrize('case', [
    'result_only', 'reordered', 'explicit_success', 'omitted_success', 'edited_result', 'edited_array', 'edited_type',
    'edited_history', 'edited_error', 'numeric_error', 'extra_field', 'opt_out', 'partial',
])
def test_tool_result_preserves_only_matching_history(gateway, case):
    async def run():
        async with gateway() as (c, app, sizes):
            history = [{'role': 'user', 'content': 'nested-call ' + 'LONG' * 25000}]
            body = {'model': 'm', 'max_tokens': 200, 'tools': [{'name': 'T', 'input_schema': {'type': 'object'}}]}
            first = await c.post('/v1/messages', json={**body, 'messages': history})
            call, = first.json()['content']
            result = {'type': 'tool_result', 'tool_use_id': call['id'], 'content': 'answer'}
            history.extend([{'role': 'assistant', 'content': [call]}, {'role': 'user', 'content': [result]}])
            sent = history[-1:]
            if case == 'omitted_success':
                result['is_error'] = False
                sent = history
            elif case == 'reordered':
                call['input']['query'] = {'b': [2, 3], 'a': 1}
                sent = history
            elif case == 'partial':
                sent = [{'role': 'user', 'content': 'extra'}, *sent]
            headers = {'x-cliweave-thread-reuse': '0'} if case == 'opt_out' else {}
            reply = await c.post('/v1/messages', headers=headers, json={**body, 'messages': sent})
            assert reply.status_code == 200 and reply.json()['stop_reason'] == 'end_turn'
            assert bool(app.state.idle_threads) == (case not in ('opt_out', 'partial'))
            history.extend([{'role': 'assistant', 'content': reply.json()['content']}, {'role': 'user', 'content': 'next'}])
            if case == 'explicit_success':
                result['is_error'] = False
            elif case == 'omitted_success':
                del result['is_error']
            elif case == 'edited_error':
                result['is_error'] = True
            elif case == 'numeric_error':
                result['is_error'] = 0
            elif case == 'extra_field':
                result['metadata'] = {'note': 'different'}
            elif case == 'edited_result':
                result['content'] = 'different'
            elif case == 'edited_array':
                call['input']['query']['b'].reverse()
            elif case == 'edited_type':
                call['input']['query']['a'] = True
            elif case == 'edited_history':
                history[0]['content'] += ' edited'
            final = await c.post('/v1/messages', json={**body, 'messages': history})
            assert final.status_code == 200
            reused = case in ('result_only', 'reordered', 'explicit_success', 'omitted_success')
            assert final.headers['x-cliweave-thread'] == ('reused' if reused else 'fresh')
            before, after = sizes()
            assert (before[0] == after[0]) == reused
            assert after[2] < 300 if reused else after[2] > 100000
            print(case, 'turn/start bytes:', before[2], after[2])
    asyncio.run(run())


@pytest.mark.parametrize("change", ["history", "system", "session", "effort", "model", "opt_out", "error", "stale-turn", "expiry", "tools", "user"])
def test_no_unsafe_reuse_or_replay(gateway, change):
    async def run():
        async with gateway(max_sessions=1, timeout=1 if change == "expiry" else 5) as (c, app, sizes):
            history = [{"role": "user", "content": "LONG"}]
            body = {"model": "m", "max_tokens": 200, "messages": history}
            res = await c.post("/v1/messages", json=body)
            assert res.status_code == 200 and len(app.state.idle_threads) == 1
            history.extend([{"role":"assistant", "content":"previous-output"}, {"role":"user","content":"next"}])
            if change == "history":
                history[0]["content"] = "edited"
            elif change == "system":
                body["system"] = "changed"
            elif change == "session":
                c.headers["x-session-id"] = "two"
            elif change == "effort":
                body["output_config"] = {"effort":"high"}
            elif change == "model":
                app.state.store.route("m", "a", "other")
            elif change == "opt_out":
                del c.headers["x-cliweave-thread-reuse"]
            elif change == "error":
                history[-1]["content"] = "fail-next"
            elif change == "stale-turn":
                history[-1]["content"] = change
            elif change == "tools":
                body["tools"] = [{"name":"T", "input_schema":{"type":"object"}}]
            elif change == "user":
                body["metadata"] = {"user_id": "someone-else"}
            elif change == "expiry":
                await asyncio.sleep(1.15)
                assert not app.state.idle_threads
            res = await c.post("/v1/messages", json=body)
            assert len(sizes()) == 2
            if change in {"error", "stale-turn"}:
                assert res.status_code == 502 and not app.state.idle_threads and sizes()[1][1] == 2
            else:
                assert res.status_code == 200 and sizes()[1][1] == 1
    asyncio.run(run())


@pytest.mark.parametrize("change", ["mode", "pool", "unchanged"])
def test_idle_thread_requires_same_egress_policy(gateway, monkeypatch, change):
    from test_nodes import enable_network_plugin

    @asynccontextmanager
    async def offline(account):
        yield {}

    monkeypatch.setattr("cliweave.bridge.node_environment", offline)

    async def run():
        async with gateway(max_sessions=1) as (c, app, sizes):
            store = app.state.store
            enable_network_plugin(store)
            node = {"type": "http", "name": "East", "server": "east.invalid", "port": 443}
            store.import_nodes([node])
            store.configure_account("a", {"egress_mode": "random"})
            history = [{"role": "user", "content": "LONG"}]
            body = {"model": "m", "max_tokens": 200, "messages": history}
            first = await c.post("/v1/messages", json=body)
            assert first.headers["x-cliweave-thread"] == "fresh"
            if change == "mode":
                store.configure_account("a", {"egress_mode": "sticky"})
            elif change == "pool":
                store.import_nodes([{**node, "name": "West", "server": "west.invalid"}])
            history.extend([{"role": "assistant", "content": "previous-output"}, {"role": "user", "content": "next"}])
            reply = await c.post("/v1/messages", json=body)
            assert reply.headers["x-cliweave-thread"] == ("reused" if change == "unchanged" else "fresh")
            assert sizes()[1][1] == (2 if change == "unchanged" else 1)
    asyncio.run(run())


@pytest.mark.parametrize('protocol', ['chat', 'responses'])
def test_tool_result_preserves_thread_across_protocols(gateway, protocol):
    async def run():
        async with gateway() as (c, app, sizes):
            user = {'role': 'user', 'content': 'LONG' * 25000}
            schema = {'type': 'object'}
            body = {'model': 'm', 'max_tokens': 200, 'tools': [{'name': 'T', 'input_schema': schema}]}
            first = await c.post('/v1/messages', json={**body, 'messages': [user]})
            call, = first.json()['content']
            result = {'type': 'tool_result', 'tool_use_id': call['id'], 'content': 'answer'}
            reply = await c.post('/v1/messages', json={**body, 'messages': [{'role': 'user', 'content': [result]}]})
            assert reply.headers['x-cliweave-thread'] == 'continued'
            tail = [{'role': 'assistant', 'content': reply.json()['content'][0]['text']}, {'role': 'user', 'content': 'next'}]
            spec = {'name': call['name'], 'parameters': schema}
            args = {'name': call['name'], 'arguments': json.dumps(call['input'])}
            if protocol == 'chat':
                tool = {'id': call['id'], 'type': 'function', 'function': args}
                history = [user, {'role': 'assistant', 'content': None, 'tool_calls': [tool]},
                           {'role': 'tool', 'tool_call_id': call['id'], 'content': 'answer'}, *tail]
                final = await c.post('/v1/chat/completions', json={'model': 'm', 'max_tokens': 200, 'messages': history,
                    'tools': [{'type': 'function', 'function': spec}]})
            else:
                history = [user, {'type': 'function_call', 'call_id': call['id'], **args},
                           {'type': 'function_call_output', 'call_id': call['id'], 'output': 'answer'}, *tail]
                final = await c.post('/v1/responses', json={'model': 'm', 'max_output_tokens': 200, 'input': history,
                    'tools': [{'type': 'function', **spec}]})
            assert final.status_code == 200
            assert final.headers['x-cliweave-thread'] == 'reused'
            before, after = sizes()
            assert before[0] == after[0] and before[2] > 100000 and after[2] < 300
    asyncio.run(run())


def test_stored_responses_stream_reuses_thread(gateway):
    async def run():
        async with gateway() as (c, app, sizes):
            res = await c.post("/v1/responses", json={"model":"m","input":"LONG","store":True,"stream":True})
            events = [json.loads(x[6:]) for x in res.text.splitlines() if x.startswith("data: ")]
            previous = events[-1]["response"]["id"]
            reply = await c.post("/v1/responses", json={"previous_response_id":previous,"input":"more"})
            assert reply.headers["x-cliweave-thread"] == "reused", reply.text
            assert sizes()[1][1] == 2
    asyncio.run(run())


@pytest.mark.parametrize('stage', ['waiting', 'idle'])
@pytest.mark.parametrize('change', ['order', 'kind', 'namespace', 'schema-type'])
def test_tool_identity_partitions_native_threads(gateway, stage, change):
    primary = {'type': 'function', 'name': 'T', 'parameters': {'type': 'object'}}
    schema = {'type': 'object', 'properties': {'input': {'type': 'string'}},
              'required': ['input'], 'additionalProperties': False}
    other = {'type': 'function', 'name': 'other', 'parameters': schema}
    changed = {**other, 'parameters': dict(reversed(list(schema.items())))}
    if change == 'kind':
        changed = {'type': 'custom', 'name': 'other'}
    elif change == 'namespace':
        changed = {'type': 'namespace', 'name': 'files', 'tools': [other]}
        other = {**other, 'name': 'files/other'}
    elif change == 'schema-type':
        other = {**other, 'parameters': {'type': 'object', 'properties': {'v': {'const': True}}}}
        changed = {**other, 'parameters': {'type': 'object', 'properties': {'v': {'const': 1}}}}
    original, updated = [primary, other], [changed, primary]

    async def run():
        async with gateway(max_sessions=1) as (c, app, sizes):
            async def post(items, tools, previous=None):
                reply = await c.post('/v1/responses', json={'model': 'm', 'input': items, 'tools': tools,
                    'store': True, 'previous_response_id': previous})
                assert reply.status_code == 200, reply.text
                return reply.json(), reply.headers['x-cliweave-thread']

            first, _ = await post('LONG', original)
            result = {'type': 'function_call_output', 'call_id': first['output'][0]['call_id'], 'output': 'done'}
            second, thread = await post([result], updated if stage == 'waiting' else original, first['id'])
            if stage == 'idle':
                assert thread == 'continued' and len(app.state.idle_threads) == 1
                _, thread = await post('next', updated, second['id'])
            if change == 'order':
                assert thread == ('continued' if stage == 'waiting' else 'reused')
                assert len({pid for pid, _, _ in sizes()}) == 1
            else:
                assert thread == 'fresh'
                assert len({pid for pid, _, _ in sizes()}) == 2
    asyncio.run(run())


def test_parallel_branches_claim_a_thread_only_once(gateway):
    async def run():
        async with gateway(max_sessions=2) as (c, app, sizes):
            history = [{"role": "user", "content": "initial"}]
            data = {"model": "m", "max_tokens": 200, "messages": history}
            assert (await c.post("/v1/messages", json=data)).status_code == 200
            history.append({"role": "assistant", "content": "previous-output"})
            async def branch(text):
                return await c.post("/v1/messages", json={**data, "messages": [*history, {"role":"user", "content":text}]})
            replies = await asyncio.gather(branch("pause-a"), branch("pause-b"))
            assert sorted(r.headers["x-cliweave-thread"] for r in replies) == ["fresh", "reused"]
            assert len({row[0] for row in sizes()}) == 2
            assert not app.state.sessions and len(app.state.idle_threads) == 2
    asyncio.run(run())


def test_interleaved_histories_keep_their_own_native_threads(gateway):
    async def run():
        async with gateway(max_sessions=2) as (c, app, sizes):
            histories = [[{"role": "user", "content": "LONG" * 25000}], [{"role": "user", "content": "side"}]]
            for step in range(3):
                for history in histories:
                    reply = await c.post("/v1/messages", json={"model": "m", "max_tokens": 200, "messages": history})
                    assert reply.headers["x-cliweave-thread"] == ("reused" if step else "fresh")
                    history.extend([{"role": "assistant", "content": reply.json()["content"]},
                                    {"role": "user", "content": "next"}])
            rows = sizes()
            assert rows[0][0] != rows[1][0] and rows[0][2] > 100000
            assert [r[0] for r in rows] == [rows[0][0], rows[1][0]] * 3
            assert max(r[2] for r in rows[2:]) < 300
            print("interleaved turn/start bytes:", [r[2] for r in rows])
    asyncio.run(run())


@pytest.mark.parametrize('variant', ['effort', 'limit', 'choice', 'schema'])
def test_identical_history_keeps_distinct_thread_variants(gateway, variant):
    async def run():
        async with gateway(max_sessions=2) as (c, app, sizes):
            def tools(value):
                return [{'name': 'T', 'input_schema': {'type': 'object', 'properties': {'v': {'const': value}}}}]

            original = {'model': 'm', 'max_tokens': 200, 'tools': tools(True)}
            changed = {**original, **{
                'effort': {'output_config': {'effort': 'high'}}, 'limit': {'max_tokens': 400},
                'choice': {'tool_choice': {'type': 'none'}}, 'schema': {'tools': tools(1)},
            }[variant]}
            history = [{'role': 'user', 'content': 'text-only ' + 'LONG' * 25000}]
            for step in range(3):
                for body in (original, changed):
                    r = await c.post('/v1/messages', json={**body, 'messages': history})
                    assert r.status_code == 200 and r.json()['content'][0]['text'] == 'previous-output'
                    assert r.headers['x-cliweave-thread'] == ('reused' if step else 'fresh')
                assert len(app.state.idle_threads) == 2
                history.extend([{'role': 'assistant', 'content': 'previous-output'}, {'role': 'user', 'content': 'next'}])
            rows = sizes()
            assert rows[0][0] != rows[1][0]
            assert [pid for pid, _, _ in rows] == [rows[0][0], rows[1][0]] * 3
            assert max(size for _, _, size in rows[2:]) < 300
    asyncio.run(run())


def test_full_idle_pool_admits_recent_threads_and_evicts_oldest(gateway):
    async def run():
        async with gateway(max_sessions=6) as (c, app, sizes):
            async def post(i, follow=False):
                history = [{"role": "user", "content": str(i)}]
                if follow:
                    history.extend([{"role": "assistant", "content": "previous-output"}, {"role": "user", "content": "next"}])
                reply = await c.post("/v1/messages", headers={"x-session-id": str(i)},
                                     json={"model": "m", "max_tokens": 200, "messages": history})
                return reply.headers["x-cliweave-thread"]
            for i in range(4):
                assert await post(i) == "fresh"
            assert await post(0, True) == "reused"
            assert await post(4) == "fresh"
            assert len(app.state.idle_threads) == 4
            assert await post(4, True) == "reused"
            assert await post(1, True) == "fresh"
            assert len(app.state.idle_threads) == 4
    asyncio.run(run())


def test_documented_claude_session_identity_enables_reuse(gateway):
    async def run():
        async with gateway() as (c, app, sizes):
            del c.headers["x-cliweave-thread-reuse"]
            del c.headers["x-session-id"]
            c.headers["x-claude-code-session-id"] = "claude-session"
            first = await c.post("/v1/messages", json={"model": "m", "max_tokens": 200,
                "messages": [{"role": "user", "content": "first"}]})
            assert first.status_code == 200 and first.headers["x-cliweave-thread"] == "fresh"
            second = await c.post("/v1/messages", json={"model": "m", "max_tokens": 200,
                "messages": [{"role": "user", "content": "first"},
                            {"role": "assistant", "content": "previous-output"},
                            {"role": "user", "content": "second"}]})
            assert second.status_code == 200 and second.headers["x-cliweave-thread"] == "reused"
            assert len(sizes()) == 2
    asyncio.run(run())


def test_shared_routing_header_never_merges_claude_sessions(gateway):
    async def run():
        async with gateway() as (c, app, sizes):
            del c.headers["x-cliweave-thread-reuse"]
            c.headers["x-claude-code-session-id"] = "a"
            history = [{"role": "user", "content": "first"}]
            data = {"model": "m", "max_tokens": 200, "messages": history}
            first = await c.post("/v1/messages", json=data)
            assert first.headers["x-cliweave-thread"] == "fresh"
            history.extend([{"role": "assistant", "content": "previous-output"}, {"role": "user", "content": "second"}])
            c.headers["x-claude-code-session-id"] = "b"
            second = await c.post("/v1/messages", json=data)
            assert second.headers["x-cliweave-thread"] == "fresh"
            assert len({pid for pid, _, _ in sizes()}) == 2
    asyncio.run(run())


def test_explicit_thread_reuse_zero_overrides_session_identity(gateway):
    async def run():
        async with gateway() as (c, app, sizes):
            c.headers["x-claude-code-session-id"] = "claude-session"
            c.headers["x-cliweave-thread-reuse"] = "0"
            first = await c.post("/v1/messages", json={"model": "m", "max_tokens": 200,
                "messages": [{"role": "user", "content": "first"}]})
            assert first.status_code == 200 and "x-cliweave-thread" not in first.headers
            assert not app.state.idle_threads
    asyncio.run(run())


def test_cache_key_alone_never_retains_native_state(gateway):
    async def run():
        async with gateway() as (c, app, sizes):
            del c.headers["x-session-id"]
            res = await c.post("/v1/responses", json={"model":"m","input":"hi","prompt_cache_key":"shared"})
            assert res.status_code == 200 and not app.state.idle_threads
            assert "x-cliweave-thread" not in res.headers
    asyncio.run(run())


def test_turn_measurement_needs_both_boundaries_and_a_post_tool_total():
    from cliweave.turn_cache import CodexTurnUsage

    groups = {}
    first = CodexTurnUsage(None, 'shared', False)
    first.observe({'inputTokens': 120, 'cachedInputTokens': 100, 'outputTokens': 7})
    first.tool('Lookup')
    first.record(groups)
    assert groups['shared/full']['measured'] == 0
    previous = first
    for total, cached in [(300, 210), (400, 280), (410, 300), (420, False), (500, 310)]:
        turn = CodexTurnUsage(previous, 'shared', False)
        turn.observe({'inputTokens': total, 'cachedInputTokens': cached, 'outputTokens': total // 10})
        turn.record(groups)
        previous = turn
    assert groups['reused/full'] == {'completed': 5, 'measured': 1, 'input_tokens': 100,
        'cached_input_tokens': 70, 'output_tokens': 10, 'tool_calls': 0, 'search_calls': 0}


def test_unknown_cache_counts_are_not_misses(tmp_path):
    store = Store(tmp_path)
    store.add_account("a", "codex")
    store.route("m", "a", "fixture")
    target = store.select("m")
    for usage in (None, {"input_tokens": 1000, "output_tokens": 10},
                  {"input_tokens": 20, "cache_read_input_tokens": 0},
                  {"input_tokens": 10, "cache_creation_input_tokens": 30, "cache_read_input_tokens": 40}):
        store.record(target, "success", usage)
    row, = Store(tmp_path).statistics()
    assert row["input_tokens"] == 1100 and row["cache_known_count"] == 2
    assert row["cache_read_input_tokens"] == 40 and row["cache_measured_input_tokens"] == 100
