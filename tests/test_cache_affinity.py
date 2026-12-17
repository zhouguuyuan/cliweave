import asyncio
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


def test_codex_tool_usage_is_settled_only_once():
    async def run():
        session = codex_bridge.CodexBridgeSession(SimpleNamespace(model='m'))
        session._configure_tools({'tools': [{'name': 'Lookup', 'input_schema': {'type': 'object'}}]})
        async def update(total, cached, output):
            await session.native_event({'method': 'thread/tokenUsage/updated', 'params': {'tokenUsage': {
                'total': {'inputTokens': total, 'cachedInputTokens': cached, 'outputTokens': output}}}})
        await update(120, 100, 7)
        task = asyncio.create_task(session._tool('req', {'tool': 't0', 'arguments': {}}))
        event = await asyncio.wait_for(session._queue.get(), 2)
        assert event['usage'] == {'input_tokens': 20, 'cache_read_input_tokens': 100, 'output_tokens': 7}
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await update(120, 100, 7)
        assert session._take_usage() is None
        await update(280, 230, 10)
        await session.native_event({'method': 'turn/completed', 'params': {'turn': {'status': 'completed'}}})
        assert session._queue.get_nowait()['usage'] == {'input_tokens': 30, 'cache_read_input_tokens': 130, 'output_tokens': 3}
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
                res = await c.post('/v1/messages', json=body(parallel), headers={'x-session-id': sid})
                assert res.status_code == 502 and res.json()['error']['type'] == 'probe', res.text
            await post('private-session')
            await post('private-session')
            await post('other')
            await asyncio.gather(post('private-session', True), post('private-session', True))
            paths, relays = zip(*observed)
            assert paths[0] == paths[1] != paths[2]
            assert paths[3] != paths[4] and paths[0] in paths[3:]
            assert len(set(relays)) == 5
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
    first = session._tool_mapping()
    session._configure_tools({'tools': tools[::-1]})
    assert first == session._tool_mapping()
    assert [tool['name'] for tool in tools] == ['Z', 'A']
    session._configure_tools({'tools': tools, 'tool_choice': {'type': 'tool', 'name': 'A'}})
    assert list(session._names) == ['t1']
