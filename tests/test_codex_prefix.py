"""分叉只复用空模板，不复用对话。原生进程替身不读取账号或联网。"""
import asyncio
import json
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_rpc_backends import FakeCodex
from test_server import client

from cliweave import server
from cliweave.accounts import Account, Store, Target
from cliweave.codex_prefix import CodexPrefixes, permit


SCRIPT = r'''
import json, os, sys
from pathlib import Path

def emit(**kw):
    print(json.dumps(kw), flush=True)

pid = str(os.getpid())
root = Path(os.environ['FIXTURE_ROOT'])
for line in sys.stdin:
    row = json.loads(line)
    method, p = row['method'], row.get('params', {})
    if method == 'initialized': continue
    with (root / 'log').open('a') as out:
        print(json.dumps([pid, method, p]), file=out)
    result = {}
    if method == 'account/read':
        result = {'account': {'type': 'chatgpt'}, 'requiresOpenaiAuth': True}
    elif method == 'config/read':
        result = {'config': {'mcp_servers': {'external': {}}}}
    elif method == 'thread/start':
        assert not p['ephemeral'] and p['environments'] == [] and 'developerInstructions' not in p
        assert p['dynamicTools'][0]['name'] == 'cw_T'
        result = {'model': p['model'], 'thread': {'id': 'root-'+pid, 'ephemeral': False}}
    elif method == 'thread/name/set':
        (root / p['threadId']).touch(exist_ok=False)
    elif method == 'thread/read':
        result = {'thread': {'id': p['threadId'], 'path': str(root / p['threadId']), 'ephemeral': False, 'preview': ''}}
    elif method == 'thread/turns/list':
        result = {'data': [], 'nextCursor': None}
    elif method == 'thread/fork':
        assert p['config'] == {'mcp_servers.external.enabled': False} and p['ephemeral'] and p['excludeTurns']
        assert 'dynamicTools' not in p and 'environments' not in p and p['developerInstructions'].startswith('private')
        result = {'model': p['model'], 'cwd': p['cwd'], 'approvalPolicy': 'never',
                  'sandbox': {'type':'workspaceWrite', 'writableRoots':[], 'networkAccess':False,
                              'excludeTmpdirEnvVar':True, 'excludeSlashTmp':True},
                  'thread': {'id':pid, 'forkedFromId':p['threadId'], 'preview':'', 'turns':[], 'ephemeral':True}}
    elif method == 'turn/start':
        assert p['threadId'] == pid and p['environments'] == []
        emit(id=row['id'], result={'turn':{'id':'1'}})
        emit(method='item/agentMessage/delta', params={'delta':'answer'})
        emit(method='turn/completed', params={'turn':{'status':'completed','id':'1'}})
        continue
    emit(id=row['id'],result=result)
'''


@pytest.fixture
def prefix_app(tmp_path, monkeypatch):
    script = tmp_path / 'native.py'
    script.write_text(SCRIPT)
    monkeypatch.setenv('FIXTURE_ROOT', str(tmp_path))
    monkeypatch.setenv('FIXTURE_MODE', 'prefix')
    monkeypatch.setattr('cliweave.codex_bridge.prepare_codex_session',
                        lambda c, cwd, m: FakeCodex(cwd, str(script), dict(os.environ)))
    store = Store(tmp_path)
    store.add_account('a', 'codex')
    store.route('m', 'a', 'fixture')
    return server.create_app(store=store, api_key='client', management_key='admin')


def test_prefix_separates_identical_native_schemas_by_wire_kind(tmp_path, prefix_app):
    function = {'type': 'function', 'name': 'T', 'parameters': {'type': 'object',
                'properties': {'input': {'type': 'string'}}, 'required': ['input'], 'additionalProperties': False}}
    custom = {'type': 'custom', 'name': 'T'}

    async def run():
        async with prefix_app.router.lifespan_context(prefix_app), client(prefix_app, {'x-api-key': 'client'}) as c:
            with permit(tmp_path, 'm', tmp_path) as marker:
                for tool, expected in [(function, 'created'), (custom, 'created'), (function, 'shared'), (custom, 'shared')]:
                    reply = await c.post('/v1/responses', headers={'x-cliweave-cache-prefix': marker}, json={
                        'model': 'm', 'input': 'question', 'instructions': 'private-rules', 'tools': [tool]})
                    assert reply.status_code == 200, reply.text
                    assert reply.headers['x-cliweave-cache-prefix'] == expected
    asyncio.run(run())
    rows = [json.loads(line) for line in (tmp_path / 'log').read_text().splitlines()]
    roots = [p['dynamicTools'] for _, method, p in rows if method == 'thread/start']
    assert len(roots) == 2 and roots[0] == roots[1]
    parents = [p['threadId'] for _, method, p in rows if method == 'thread/fork']
    assert len(set(parents)) == 2 and parents[:2] == parents[2:]


def test_independent_processes_share_only_empty_template(tmp_path, prefix_app):
    app = prefix_app

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client'}) as c:
            async def start(text, invalid=None):
                body = {'model': 'm', 'input': text, 'instructions': 'private-' + text, 'prompt_cache_key': 'foreign-id',
                        'tools': [{'type': 'function', 'name': 'T', 'parameters': {'type': 'object'}}]}
                with permit(tmp_path, 'm', tmp_path) as marker:
                    return await c.post('/v1/responses', json=body, headers={'session-id': text,
                                        'x-cliweave-cache-prefix': invalid or marker})
            assert (await start('untrusted', '../foreign-id')).status_code == 403
            assert not (tmp_path / 'log').exists()
            results = await asyncio.gather(start('ALPHA'), start('BETA'))
            assert [r.status_code for r in results] == [200, 200], [r.text for r in results]
            assert {r.headers['x-cliweave-cache-prefix'] for r in results} == {'created', 'shared'}
            assert all(r.headers['x-cliweave-thread'] == 'fresh' for r in results)
            assert not app.state.sessions and not app.state.idle_threads
            parent, = tmp_path.glob('root-*')
            parent.write_text('injected non-turn item')
            assert (await start('GAMMA')).is_error

    asyncio.run(run())
    rows = [json.loads(line) for line in (tmp_path / 'log').read_text().splitlines()]
    root, = [p for _, method, p in rows if method == 'thread/start']
    assert all(s not in str(root) for s in ('private-', 'ALPHA', 'BETA', 'foreign-id'))
    forks = {pid: p for pid, m, p in rows if m == 'thread/fork'}
    assert len(forks) == 2 and len({p['threadId'] for p in forks.values()}) == 1
    turns = [(pid, p['input'][0]['text']) for pid, m, p in rows if m == 'turn/start']
    assert len(turns) == 2
    for pid, text in turns:
        assert [s for s in ('ALPHA', 'BETA', 'GAMMA') if s in text] == [forks[pid]['developerInstructions'][8:]]


def test_prefix_scope_and_fail_closed(tmp_path):
    cache = CodexPrefixes()
    target = Target('model', Account('id', 'codex', None), 'alias', 1)
    bridge = SimpleNamespace(target=target, prefix_project='project', choice={'type': 'auto'}, http_catalog={})
    roots = []
    mode = 'ok'

    async def rpc(method, p):
        if method == 'thread/start':
            parent = str(len(roots))
            roots.append(parent)
            (tmp_path / parent).touch()
            return {'model': bridge.target.model, 'thread': {'id': parent, 'ephemeral': False}}
        parent = p['threadId']
        path = tmp_path / parent
        if method == 'thread/read':
            return {'thread': {'id': parent, 'path': str(path), 'ephemeral': False, 'preview': ''}}
        if method == 'thread/turns/list':
            return {'data': [1] if mode == 'used' else [], 'nextCursor': None}
        if method == 'thread/fork':
            assert mode != 'used'
            if mode == 'cancel':
                raise asyncio.CancelledError
            if mode == 'changed':
                path.write_text('unexpected')
            return {'model': bridge.target.model, 'cwd': 'tmp', 'approvalPolicy': 'never',
                    'sandbox': {'type': 'workspaceWrite', 'writableRoots': [], 'networkAccess': mode == 'network',
                                'excludeTmpdirEnvVar': True, 'excludeSlashTmp': True},
                    'thread': {'id': 'child', 'forkedFromId': parent, 'preview': '', 'turns': [], 'ephemeral': mode != 'persistent'}}
    bridge.request = rpc

    async def start(schema='object'):
        return await cache.fork(bridge, {'cwd': 'tmp', 'model': bridge.target.model},
                                [{'name': 'T', 'inputSchema': {'type': schema}}], {}, {}, {})

    async def run():
        nonlocal mode
        await start()
        await start('string')
        bridge.choice = {'type': 'required'}
        await start()
        bridge.choice = {'type': 'auto'}
        for other in [replace(target, registered_at=2), replace(target, model='other'),
                      replace(target, account=replace(target.account, id='new')),
                      replace(target, account=replace(target.account, node_config='other'))]:
            bridge.target = other
            await start()
        assert len(roots) == 7
        bridge.target = target
        for mode in ['used', 'network', 'persistent', 'changed', 'cancel']:
            with pytest.raises(asyncio.CancelledError if mode == 'cancel' else ValueError):
                await start()
        mode = 'ok'
        await start()
        (tmp_path / roots[-1]).unlink()
        with pytest.raises(FileNotFoundError):
            await start()
        cache._remaining = 0
        with pytest.raises(ValueError, match='budget'):
            await start()
    asyncio.run(run())
