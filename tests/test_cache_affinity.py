import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_server import FakeSession, body, client

from cliweave import codex_bridge, server
from cliweave.accounts import Store
from cliweave.rpc_bridge import history_prompt


def pool(tmp_path, count=5):
    store = Store(tmp_path)
    for i in range(count):
        directory = tmp_path / str(i)
        directory.mkdir()
        store.add_account(str(i), 'codex', str(directory))
        store.route('official-alias', str(i), 'astra')
    return store


def test_atomic_spread_and_restart(tmp_path):
    store = pool(tmp_path)
    ids = [f'private-session-{i}' for i in range(15)]
    with ThreadPoolExecutor(max_workers=5) as executor:
        targets = list(executor.map(lambda sid: store.select('official-alias', session_id=sid), ids))
    assert sorted(t.account.id for t in targets) == sorted('01234' * 3)
    reopened = Store(tmp_path)
    for sid, target in reversed(list(zip(ids, targets))):
        assert reopened.select('official-alias', session_id=sid) == target
    assert b'private-session' not in store.path.read_bytes()
    store.remove('0')
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM route_bindings').fetchone()[0] == 12


def test_expiry_quota_race_and_required_target(tmp_path):
    store = pool(tmp_path, 2)
    def pick(sid, **kw):
        return store.select('official-alias', session_id=sid, **kw)
    a, b = pick('first'), pick('second')
    for _ in range(6):
        assert pick('first') == a
    with store.db() as db:
        db.execute('UPDATE route_bindings SET expires=0 WHERE account_id=?', (a.account.id,))
    assert pick('third') == a
    assert pick('third', required=b) == b
    store.note_result(b, error={'error': {'code': 'rate_limit'}})
    store.note_result(b, success=True)
    with pytest.raises(ValueError):
        pick('third', required=b)
    assert pick('third') == a


def test_same_account_concurrent_starts_and_session_header(tmp_path, monkeypatch):
    store = pool(tmp_path, 1)
    async def run():
        barrier = asyncio.Barrier(5)
        class Concurrent(FakeSession):
            async def start(self, request):
                if len(store.routes()) == 1:
                    await asyncio.wait_for(barrier.wait(), 3)
                return await super().start(request)
        monkeypatch.setattr(codex_bridge, 'CodexBridgeSession', Concurrent)
        app = server.create_app(store=store, api_key='client', management_key='admin')
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client'}) as c:
            async def post(i):
                response = await c.post('/v1/messages', json=body(), headers={'x-session-id': str(i)})
                assert response.status_code == 200, response.text
                return response.headers['x-cliweave-account']
            assert await asyncio.gather(*(post(i) for i in range(5))) == ['0'] * 5
            assert not app.state.sessions
            store.add_account('new', 'codex')
            store.route('official-alias', 'new', 'astra')
            assert await post(0) == '0'
            assert await post(5) == 'new'
    asyncio.run(run())


def test_cache_markers_and_wire_order_do_not_change_prefix():
    text = {'type': 'text', 'text': 'same  text'}
    marked = {'text': 'same  text', 'type': 'text', 'cache_control': {'type': 'ephemeral'}}
    def prompt(block):
        return history_prompt({'system': [block], 'messages': [{'role': 'user', 'content': [block]}]})
    assert prompt(text) == prompt(marked)
    assert prompt(text) != prompt({**text, 'text': 'same text'})
    assert 'cache_control' in marked


def test_equivalent_wire_forms_preserve_long_prefix():
    def block(text):
        return {'type': 'text', 'text': text, 'cache_control': {'type': 'ephemeral'}}

    policy = 'policy  \n' * 1024
    text = '数据  ' * 2048
    def render(wrap, tail):
        return history_prompt({'system': wrap(policy), 'messages': [
            {'role': 'user', 'content': wrap(text)},
            {'role': 'assistant', 'content': wrap('answer')},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'x', 'content': wrap(text)}]},
            {'role': 'user', 'content': tail},
        ]})
    plain = render(lambda value: value, 'first')
    marked = render(lambda value: [block(value)], 'first')
    assert plain == marked
    assert render(lambda value: [block(value)], 'second').startswith(plain.split('"first"')[0])
    assert json.loads(plain)['system'] == policy
    assert history_prompt({'messages': []}) == history_prompt({'system': '', 'messages': []})
    extra = {**block('source'), 'citations': [{'index': 0}]}
    assert 'citations' in history_prompt({'messages': [{'role': 'user', 'content': [extra]}]})


def test_inline_reencoding_does_not_reinject_instructions():
    messages = [{'role': 'system', 'content': 'policy'}, {'role': 'assistant', 'content': 'ok'}]
    before = server._process_controls({**body(), 'messages': messages})
    messages[0]['content'] = [{'type': 'text', 'text': 'policy', 'cache_control': {'type': 'ephemeral'}}]
    after = server._process_controls({**body(), 'messages': messages})
    assert before == after
    messages[0]['content'][0]['text'] = 'updated'
    current = server._process_controls({**body(), 'messages': messages})
    updates = server._system_context_updates(before, current, messages)
    assert len(updates) == 1 and 'updated' in str(updates) and 'cache_control' not in str(updates)


def test_schema_object_order_is_stable_but_arrays_are_not_reordered():
    session = codex_bridge.CodexBridgeSession(SimpleNamespace(model='m'))
    def wire(schema):
        session._configure_tools({'tools': [{'name': 'T', 'input_schema': schema}]})
        return json.dumps(session._native_tools())
    props = {'z': {'type': 'string', 'enum': ['z', 'a']}, 'a': {'type': 'integer'}}
    schema = {'type': 'object', 'properties': props}
    assert wire(schema) == wire({'properties': dict(reversed(props.items())), 'type': 'object'})
    assert list(props) == ['z', 'a']
    assert wire(schema) != wire({'type': 'object', 'properties': {**props, 'z': {'type': 'string', 'enum': ['a', 'z']}}})


def test_openai_cache_key_pins_route_without_becoming_owner(tmp_path, monkeypatch):
    store = pool(tmp_path, 2)
    monkeypatch.setattr(codex_bridge, 'CodexBridgeSession', FakeSession)
    app = server.create_app(store=store, api_key='client', management_key='admin')

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client'}) as c:
            async def post(key, chat=False, headers=None):
                data = {'messages': body()['messages']} if chat else {'input': 'Test'}
                path = '/v1/chat/completions' if chat else '/v1/responses'
                return await c.post(path, headers=headers, json={**data, 'model': 'official-alias', 'prompt_cache_key': key})
            first = await post('private-prefix')
            assert first.status_code == 200, first.text
            route = first.headers['x-cliweave-account']
            session = FakeSession.instances[-1]
            assert 'private-prefix' not in history_prompt(session.started)
            assert 'metadata' not in session.started and 'prompt_cache_key' not in session.started
            assert (await post('private-prefix', True)).headers['x-cliweave-account'] == route
            assert FakeSession.instances[-1].workspace_path == session.workspace_path
            other = await post('private-prefix', headers={'x-session-id': 'other'})
            assert other.headers['x-cliweave-account'] != route
            assert (await post('other', headers={'session_id': 'other'})).headers['x-cliweave-account'] == other.headers['x-cliweave-account']
            assert (await post(['invalid'])).status_code == 400
            assert b'private-prefix' not in store.path.read_bytes()
    asyncio.run(run())


@pytest.mark.parametrize('timing', ['before', 'after', 'late', 'missing'])
def test_codex_tool_usage_is_settled_only_once(timing):
    async def run():
        session = codex_bridge.CodexBridgeSession(SimpleNamespace(model='m'))
        session._configure_tools({'tools': [{'name': 'Lookup', 'input_schema': {'type': 'object'}}]})
        async def update(total, cached, output):
            await session.native_event({'method': 'thread/tokenUsage/updated', 'params': {'tokenUsage': {
                'total': {'inputTokens': total, 'cachedInputTokens': cached, 'outputTokens': output}}}})
        if timing == 'before':
            await update(120, 100, 7)
        await session.native_event({'id': 'req', 'method': 'item/tool/call',
                                    'params': {'tool': 'cw_Lookup', 'arguments': {}}})
        assert session._waiters and not session._queue.empty()
        assert (await asyncio.wait_for(session.prefetch(), 2))['type'] == 'ready'
        if timing == 'after':
            # 计数也可能在预取完成后、HTTP 实际交付前到达。
            await update(120, 100, 7)
        event = await session.event()
        replies = []
        async def capture(row):
            replies.append(row)
        session.write_rpc = capture
        await session.send({'id': event['id'], 'content': [{'type': 'text', 'text': 'ok'}]})
        await asyncio.wait_for(asyncio.gather(*session._tasks), 2)
        assert len(replies) == 1 and replies[0]['id'] == 'req' and not session._waiters
        if timing in ('late', 'missing'):
            assert event['usage'] is None
        else:
            assert event['usage'] == {'input_tokens': 20, 'cache_read_input_tokens': 100, 'output_tokens': 7}
        if timing != 'missing':
            await update(120, 100, 7)
        await update(280, 230, 10)
        await session.native_event({'method': 'turn/completed', 'params': {'turn': {'status': 'completed'}}})
        done = session._queue.get_nowait()['usage']
        settled = [u for u in (event['usage'], done) if u]
        # Every provider token is counted exactly once across the tool and final responses.
        assert sum(u['input_tokens'] + u['cache_read_input_tokens'] for u in settled) == 280
        assert sum(u['cache_read_input_tokens'] for u in settled) == 230
        assert sum(u['output_tokens'] for u in settled) == 10
        await session.close()
    asyncio.run(run())


def test_codex_missing_cache_baseline_does_not_credit_prior_reads():
    async def run():
        session = codex_bridge.CodexBridgeSession(SimpleNamespace(model='m'))
        for total, cached, expected in [(100, None, None), (300, 150, None), (400, 230, 80)]:
            counters = {'inputTokens': total, 'outputTokens': total // 10}
            if cached is not None:
                counters['cachedInputTokens'] = cached
            await session.native_event({'method': 'thread/tokenUsage/updated', 'params': {'tokenUsage': {'total': counters}}})
            usage = session._take_usage()
            assert usage.get('cache_read_input_tokens') == expected
            assert usage['input_tokens'] == (200 if total == 300 else 100) - (expected or 0)
        await session.close()
    asyncio.run(run())


def test_codex_delivers_tools_before_usage_that_depends_on_their_results():
    async def run():
        session = codex_bridge.CodexBridgeSession(SimpleNamespace(model='m'))
        session._configure_tools({'tools': [{'name': 'Lookup', 'input_schema': {'type': 'object'}}]})
        replies = []

        async def capture(row):
            replies.append(row['id'])

        session.write_rpc = capture
        try:
            for i in range(8):
                await session.native_event({'id': i, 'method': 'item/tool/call',
                                            'params': {'tool': 'cw_Lookup', 'arguments': {'i': i}}})
            # 本地内存队列，无进程或网络；不能为每个工具串行等待 50 ms。
            async with asyncio.timeout(0.25):
                for i in range(8):
                    assert (await session.prefetch())['type'] == 'ready'
                    event = await session.event()
                    assert event['input'] == {'i': i} and event['usage'] is None
                    await session.send({'id': event['id'], 'content': []})
                await asyncio.gather(*session._tasks)
            assert replies == list(range(8))
            await session.native_event({'method': 'thread/tokenUsage/updated', 'params': {'tokenUsage': {
                'total': {'inputTokens': 100, 'cachedInputTokens': 80, 'outputTokens': 2}}}})
            await session.native_event({'method': 'turn/completed', 'params': {'turn': {'status': 'completed'}}})
            assert (await session.event())['usage'] == {'input_tokens': 20, 'cache_read_input_tokens': 80, 'output_tokens': 2}
        finally:
            await session.close()
    asyncio.run(run())


def test_claude_session_affinity_without_pinning_an_entire_user(tmp_path, monkeypatch):
    store = pool(tmp_path, 2)
    monkeypatch.setattr(codex_bridge, 'CodexBridgeSession', FakeSession)
    app = server.create_app(store=store, api_key='client', management_key='admin')

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client'}) as c:
            async def post(user, **headers):
                payload = {**body(), 'metadata': {'user_id': user}}
                response = await c.post('/v1/messages', json=payload, headers=headers)
                assert response.status_code == 200, response.text
                return response.headers['x-cliweave-account']

            a = await post('user', **{'X-Claude-Code-Session-Id': 'one'})
            assert await post('{"device_id":"d","session_id":"one"}') == a
            b = await post('{"session_id":"two"}')
            assert a != b
            assert await post('{"session_id":"two"}', **{'x-claude-code-session-id': 'one'}) == a
            assert await post('user', **{'x-session-id': 'two', 'x-claude-code-session-id': 'one'}) == b
            for user in ('user', '{broken', '{"session_id":42}', '{"session_id":""}'):
                await post(user)
            with store.db() as db:
                assert db.execute('SELECT count(*) FROM route_bindings').fetchone()[0] == 2
    asyncio.run(run())


def test_native_cwd_reuses_only_the_path_and_isolates_parallel_turns(tmp_path, monkeypatch):
    store = pool(tmp_path, 1)
    observed = []
    barrier = asyncio.Barrier(2)

    class Probe(codex_bridge.CodexBridgeSession):
        async def start(self, request):
            self.setup(request)
            path = Path(self.cwd)
            assert not list(path.iterdir())
            assert 'private-session' not in self.cwd
            (path / 'marker').write_text('private')
            observed.append((path, self._tmp.name))
            if request['stream']:
                await asyncio.wait_for(barrier.wait(), 3)
            return {'type': 'error', 'error': {'code': 'probe', 'message': 'no inference'}}

    monkeypatch.setattr(codex_bridge, 'CodexBridgeSession', Probe)
    app = server.create_app(store=store, api_key='client', management_key='admin')

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client'}) as c:
            async def post(sid, parallel=False):
                res = await c.post('/v1/messages', json=body(parallel), headers={'x-session-id': sid} if sid else {})
                assert res.status_code == 502 and res.json()['error']['type'] == 'probe', res.text
            await post('private-session')
            await post('private-session')
            await post('other')
            await asyncio.gather(post('private-session', True), post('private-session', True))
            await asyncio.gather(post('private-session', True), post('private-session', True))
            await post(None)
            await post(None)
            paths, relays = zip(*observed)
            assert paths[0] == paths[1] != paths[2]
            assert paths[3] != paths[4] and paths[0] in paths[3:]
            assert set(paths[3:5]) == set(paths[5:7])
            assert paths[7] == paths[8] and paths[7] not in paths[:7]
            assert len(set(relays)) == 9
            assert not any(path.exists() for path in paths)
    asyncio.run(run())


def test_nested_breakpoints_preserve_tool_payloads():
    args = {'cache_control': 'business data', 'z': 2, 'a': 1}
    def prompt(text):
        return history_prompt({'messages': [
            {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'x', 'name': 'T', 'input': args}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'x', 'content': [text]}]},
        ]})
    marked = {'type': 'text', 'text': 'result', 'cache_control': {'type': 'ephemeral'}}
    actual = prompt(marked)
    assert actual == prompt({'text': 'result', 'type': 'text'})
    assert '"cache_control":"business data","z":2,"a":1' in actual
    assert 'cache_control' in marked


@pytest.mark.parametrize('bridge', [server.ClaudeBridgeSession, codex_bridge.CodexBridgeSession])
def test_catalog_order_is_stable_without_mutating_caller(bridge):
    session = bridge(SimpleNamespace(model='m'))
    tools = [{'name': name, 'input_schema': {'type': 'object'}} for name in ('Z', 'A')]
    session._configure_tools({'tools': tools})
    first = session._native_tools()
    session._configure_tools({'tools': tools[::-1]})
    assert first == session._native_tools()
    assert [tool['name'] for tool in tools] == ['Z', 'A']
    session._configure_tools({'tools': tools, 'tool_choice': {'type': 'tool', 'name': 'A'}})
    assert list(session._names) == ['cw_A']
