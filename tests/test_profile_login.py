"""隔离账号的管理接口与原生授权协议；不调用真实登录或模型。"""
import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest

from cliweave.accounts import Store
from cliweave.server import create_app


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    executable = tmp_path / 'codex'
    executable.write_text('''#!/usr/bin/env python3
import sys, json, os, pathlib
home = pathlib.Path(os.environ['CODEX_HOME'])
assert home.parent.name == 'profiles'
assert 'OPENAI_API_KEY' not in os.environ
mode = home.name
signed = (home / 'confirmed').exists()
def emit(**kwargs): print(json.dumps(kwargs), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    method = req['method']
    if method == 'initialized': continue
    result = {}
    if method == 'account/read':
        result = {'requiresOpenaiAuth': True, 'account': {'type':'chatgpt','email':'private@invalid'} if signed else None}
    elif method == 'account/login/start':
        assert req['params'] == {'type':'chatgpt'}
        result = {'type':'chatgpt','loginId':'native-private','authUrl': 'https://auth.openai.com/test?state=private'}
        if mode == 'bad': result['authUrl'] = 'https://auth.openai.com.invalid/test'
    elif method == 'account/login/cancel':
        assert req['params'] == {'loginId':'native-private'}
        (home/'cancelled').touch()
    elif method == 'model/list':
        assert signed
        result = {'data': [{'id':'example','isDefault':True}]}
    elif method == 'account/rateLimits/read':
        assert signed
        result = {'rateLimits':{'primary':{'usedPercent':25,'windowDurationMins':300,'resetsAt':2000000000}}}
    else: assert method == 'initialize'
    emit(id=req['id'],result=result)
    if method == 'account/login/start':
        emit(method='account/login/completed',params={'loginId':'unrelated','success':True})
        if mode in ('work','unverified'):
            if mode == 'work':
                signed = True
                (home / 'confirmed').touch()
            emit(method='account/login/completed',params={'loginId':'native-private','success':True})
''')
    executable.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('OPENAI_API_KEY', 'must-not-be-forwarded')
    store = Store(tmp_path / 'registry')
    from cliweave import market
    market.install(store, {'id': 'gpt-login'})
    market.configure(store, 'gpt-login', True)
    store.add_account('local', 'codex')
    store.add_account('external', 'codex', str(tmp_path))
    return create_app(store=store, api_key='inference', management_key='admin')


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://127.0.0.1/v0/management/', headers={'x-api-key': 'admin'})


async def register(c, name):
    reply = await c.post('accounts', json={'provider': 'codex', 'id': name, 'isolated': True})
    assert reply.status_code == 200, reply.text
    return 'accounts/' + name + '/login'


@pytest.mark.parametrize('name', ['work', 'unverified', 'bad'])
def test_managed_login_and_quota(gateway, name):
    async def run():
        async with gateway.router.lifespan_context(gateway), client(gateway) as c:
            from cliweave import market
            market.install(gateway.state.store, {'id': 'account-policy'})
            market.configure(gateway.state.store, 'account-policy', True)
            start = await register(c, name)
            reply = await c.post(start, json={})
            if name == 'bad':
                assert reply.status_code == 409 and 'invalid/test' not in reply.text
                return
            assert reply.status_code == 200 and reply.headers['cache-control'] == 'no-store'
            assert set(reply.json()) == {'id', 'authorization_url'}
            path = start + '/' + reply.json()['id']
            async with asyncio.timeout(4):
                while (state := await c.get(path)).json()['phase'] == 'waiting':
                    await asyncio.sleep(.01)
            assert not any(x in state.text for x in ('private', 'authUrl', 'authorization_url'))
            if name == 'unverified':
                assert state.json()['phase'] == 'failed'
                assert not any('policy' in a for a in gateway.state.store.accounts())
                return
            assert state.json()['phase'] == 'authenticated'
            assert (await c.post('accounts/work/check')).json()['status'] == 'authenticated'
            assert (await c.post(start, json={})).status_code == 409
            quota = (await c.post('accounts/work/quota')).json()
            assert quota['windows'][0]['remaining_percent'] == 75
            for action in ('reset_state', 'reset_usage'):
                assert (await c.post('accounts/bulk', json={'ids': ['work'], 'action': action})).json()['provider_limits_reset'] is False
            rows = {a['id']: a for a in (await c.get('accounts')).json()['data']}
            assert rows['work']['quota']['windows'] == quota['windows'] and rows['local']['authentication'] == 'unknown'
            assert rows['work']['policy'] == {'auto_reset': True, 'remove_invalid': True, 'last_result': None}
            assert 'policy' not in rows['external']
            assert rows['work']['managed_codex'] and not rows['external']['managed_codex']
            assert 'private' not in json.dumps(rows) and not gateway.state.store.routes()
            models = (await c.get('accounts/work/models')).json()['data']
            assert models == [{'id': 'example', 'default': True}]
            alias = 'work/example'
            assert (await c.post('routes', json={'alias': alias, 'account_id': name, 'model': models[0]['id']})).is_success
            listed = await c.get('http://127.0.0.1/v1/models', headers={'x-api-key': 'inference'})
            assert [entry['id'] for entry in listed.json()['data']] == [alias]
            assert (await c.post(start, json={})).status_code == 409
    asyncio.run(run())


@pytest.mark.parametrize('change', ['enable', 'disable', 'write_error'])
def test_policy_during_signin(gateway, monkeypatch, change):
    import sqlite3
    from cliweave import account_policy, market

    store = gateway.state.store
    market.install(store, {'id': 'account-policy'})
    if change != 'enable':
        market.configure(store, 'account-policy', True)

    def fail_write(*args):
        raise sqlite3.OperationalError('private storage detail')

    if change == 'write_error':
        monkeypatch.setattr(account_policy, 'login_complete', fail_write)

    async def run():
        signin = gateway.state.codex_signin
        original = signin._wait_login
        ready = asyncio.Event()

        async def wait_login(row, callback):
            await ready.wait()
            await original(row, callback)

        monkeypatch.setattr(signin, '_wait_login', wait_login)
        async with gateway.router.lifespan_context(gateway), client(gateway) as c:
            start = await register(c, 'work')
            session = (await c.post(start, json={})).json()['id']
            if change != 'write_error':
                market.configure(store, 'account-policy', change == 'enable')
            ready.set()
            await asyncio.wait_for(signin.sessions[session].task, 4)
            result = (await c.get(start + '/' + session)).json()
            assert result['phase'] == 'authenticated' and result['error'] is None
            assert ('warning' in result) == (change == 'write_error')
            assert 'private storage detail' not in str(result)
            assert not any('policy' in a for a in store.accounts())

    asyncio.run(run())


def test_twenty_distinct_local_registrations(gateway):
    async def run():
        async with gateway.router.lifespan_context(gateway), client(gateway) as c:
            ids = [f'profile-{n}' for n in range(20)]
            for name in ids:
                await register(c, name)
            data = (await c.get('accounts')).json()['data']
            profiles = {a['id']: Path(a['directory']) for a in data if a['managed_codex']}
            assert set(profiles) == set(ids) and len(set(profiles.values())) == 20
            assert all(p.is_dir() and p.stat().st_mode & 0o077 == 0 for p in profiles.values())
            for action in ('disable', 'reset_state', 'reset_usage'):
                response = await c.post('accounts/bulk', json={'ids': ids, 'action': action})
                assert response.json()['affected'] == 20
            data = (await c.get('accounts')).json()['data']
            assert {a['id'] for a in data if a['enabled']} == {'external', 'local'}
            assert not gateway.state.codex_signin.sessions
    asyncio.run(run())


def test_management_only_profile_binding_cancellation_and_shutdown(gateway):
    async def run():
        async with gateway.router.lifespan_context(gateway), client(gateway) as c:
            one, two = await register(c, 'one'), await register(c, 'two')
            for path in ('accounts/local/login', 'accounts/external/login'):
                assert (await c.post(path, json={})).status_code == 409
            assert (await c.post(one, headers={'x-api-key': 'inference'}, json={})).status_code == 401
            assert (await c.post(one, json={'token': 'no'})).status_code == 400
            ident = (await c.post(one, json={})).json()['id']
            active = one + '/' + ident
            assert (await c.post(two, json={})).status_code == 409
            assert (await c.delete(two + '/' + ident)).status_code == 404
            assert (await c.delete('accounts/one')).status_code == 409
            assert (await c.post('accounts/bulk', json={'ids': ['one'], 'action':'remove'})).status_code == 409
            assert (await c.post('routes', json={'account_id':'one','alias':'a','model':'m'})).status_code == 409
            assert (await c.get(active)).json()['phase'] == 'waiting'
            assert (await c.delete(active)).json()['phase'] == 'cancelled'
            assert (await c.post(two, json={})).status_code == 200
            assert (await c.get(active)).status_code == 404
        for name in ('one', 'two'):
            assert Path(gateway.state.store.account(name).directory, 'cancelled').exists()
    asyncio.run(run())
