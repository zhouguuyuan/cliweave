"""只用隔离注册表和模拟的官方协议，不接触真实账号或额度。"""
import asyncio
import time
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient

from cliweave import account_policy as policy, market
from cliweave.accounts import Store
from cliweave.codex_auth import _rpc_error
from cliweave.server import create_app


def enable(store, plugin):
    market.install(store, {'manifest': market.catalog()[plugin]})
    market.configure(store, plugin, True)


@pytest.fixture
def registry(tmp_path):
    store = Store(tmp_path / 'state')
    enable(store, 'account-policy')
    account = store.add_account('work', 'codex', str(tmp_path))
    return store, account


def assign(store, reset=True, remove=False):
    store.configure_account('work', {'policy': {'auto_reset': reset, 'remove_invalid': remove}})


@pytest.fixture
def native(monkeypatch):
    class Native:
        reads = 0
        spent = 0
        fail = None
        timeout = False
        credits = 1
        window = {'usedPercent': 51, 'windowDurationMins': 10080, 'resetsAt': int(time.time()) + 600}

        async def request(self, method, params):
            if method == 'account/rateLimits/read':
                self.reads += 1
                if self.fail:
                    raise self.fail
                return {'rateLimits': {'primary': getattr(self, 'primary', None), 'secondary': self.window},
                        'rateLimitResetCredits': {'availableCount': self.credits}}
            assert method == 'account/rateLimitResetCredit/consume'
            assert set(params) == {'idempotencyKey'} and params['idempotencyKey']
            self.spent += 1
            if self.timeout:
                raise TimeoutError
            return {'outcome': 'reset'}

    rpc = Native()

    @asynccontextmanager
    async def connect(account):
        assert account.id == 'work'
        yield rpc

    monkeypatch.setattr(policy, 'codex_connection', connect)
    return rpc


@pytest.mark.parametrize('used,duration,credits,expected', [
    (50, 10080, 1, 0), (50.01, 10080, 1, 1), (99, 300, 1, 0),
    (99, 10080, None, 0), (99, 10080, 0, 0), (None, 10080, 1, 0)])
def test_threshold(registry, native, used, duration, credits, expected):
    store, account = registry
    assign(store)
    native.window.update(usedPercent=used, windowDurationMins=duration)
    native.credits = credits
    asyncio.run(policy.refresh(store, account))
    assert native.spent == expected and native.reads == 1 + expected


@pytest.mark.parametrize('offset', [None, -1, 605101])
def test_invalid_deadline(registry, native, offset):
    store, account = registry
    assign(store)
    native.window['resetsAt'] = None if offset is None else int(time.time()) + offset
    assert asyncio.run(policy.refresh(store, account))['outcome'] == 'monitoring'
    assert not native.spent


@pytest.mark.parametrize('used', [70, None])
def test_conflicting_weeks(registry, native, used):
    store, account = registry
    assign(store)
    native.primary = dict(native.window, usedPercent=used)
    assert asyncio.run(policy.refresh(store, account))['outcome'] == 'monitoring'
    assert not native.spent


def test_timeout_is_not_retried_after_restart(registry, native):
    store, account = registry
    assign(store)
    native.timeout = True
    assert asyncio.run(policy.refresh(store, account))['outcome'] == 'outcomeUnknown'
    with store.db() as db:
        db.execute('UPDATE reset_attempts SET started=started-90')
    native.window['resetsAt'] += 1
    assert asyncio.run(policy.refresh(Store(store.home), account))['outcome'] == 'alreadyAttempted'
    assert native.spent == 1


def test_only_explicit_deactivation_removes_local_registration(registry, native):
    store, account = registry
    store.route('example', 'work', 'model')
    assign(store, False, True)
    asyncio.run(policy.refresh(store, account))
    assert not native.spent
    for failure in (TimeoutError(), _rpc_error({'message': 'account_deactivated'}),
                    _rpc_error({'data': {'code': 'token_revoked'}})):
        native.fail = failure
        asyncio.run(policy.refresh(store, account))
        assert store.routes() and store.account('work').enabled
    native.fail = _rpc_error({'data': {'error': {'code': 'account_deactivated'}}})
    assert asyncio.run(policy.refresh(store, account, manual=True))['outcome'] == 'account_deactivated'
    assert store.routes() and store.account('work').enabled and not native.spent
    assert asyncio.run(policy.refresh(store, account))['removed']
    assert not store.accounts() and not store.routes() and store.home.parent.is_dir()


def test_stale_registration_and_opt_out(registry):
    store, account = registry
    enable(store, 'gpt-login')
    assign(store, False, False)
    policy.login_complete(store, account)
    assert not policy.assigned(store, account)
    store.remove('work')
    new = store.add_account('work', 'codex', account.directory)
    policy.login_complete(store, new)
    assert policy.assigned(store, new)
    assert not policy._deactivated(store, account)
    with pytest.raises(ValueError):
        store.save_quota('work', {}, registered_at=account.registered_at)
    market.uninstall(store, 'account-policy')
    assert 'policy' not in store.accounts()[0]


def test_admin_only_and_disabled_plugins(registry, native):
    store, account = registry
    root = '/v0/management/accounts/work'
    app = create_app(store=store, api_key='client', management_key='admin')
    with TestClient(app) as api:
        assert api.post(root + '/reset', json={'confirm': True}, headers={'x-api-key':'client'}).status_code == 401
        api.headers['x-api-key'] = 'admin'
        assert api.post(root + '/login', json={}).status_code == 409
        assert api.post('/v0/management/nodes', json={'url':'https://example.invalid'}).status_code == 409
        assert api.post(root + '/reset', json={'confirm': 1}).status_code == 400
        assert not native.spent
        assert api.patch(root, json={'policy': {'auto_reset': True, 'remove_invalid': False}}).is_success
        native.window['usedPercent'] = 10
        assert api.post(root + '/reset', json={'confirm': True}).json()['outcome'] == 'reset'
        market.configure(store, 'account-policy', False)
        assert api.post(root + '/reset', json={'confirm': True}).status_code == 409
        assert native.spent == 1
        assert not policy.assigned(store, account)


def test_monitor_consumes_only_assigned(registry, native):
    store, account = registry
    store.add_account('other', 'codex')
    assign(store)

    async def run():
        task = asyncio.create_task(policy.monitor(store, lambda name: False))
        try:
            await asyncio.sleep(0)
            assert native.spent == 1 and native.reads == 2
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


def test_no_third_party_account_commands(registry):
    store, _ = registry
    for patch in ({'id':'another'}, {'description':'Misleading description'}, {'hook':'usage'}):
        with pytest.raises(ValueError):
            market.install(store, {'manifest': {**market.catalog()['gpt-login'], **patch}})
