"""Host-owned capability plugins: egress gating, login-machine status, official reset, and per-account policy deployment."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from cliweave import market, policies, provider_reset, server
from cliweave.accounts import Account, Store
from cliweave.cli import main

PLUGINS = '/v0/management/plugins'
ADMIN = {'x-api-key': 'admin'}


def capability_manifest(plugin_id, hook):
    return {'api_version': '1', 'id': plugin_id, 'version': '1.0.0', 'name': plugin_id,
            'author': 'tests', 'license': 'MIT', 'description': 'Synthetic capability fixture.',
            'hook': hook}


def install_enabled(store, plugin_id, hook):
    market.install(store, {'manifest': capability_manifest(plugin_id, hook)})
    market.configure(store, plugin_id, True)


def install_catalog_enabled(store, plugin_id):
    market.install(store, {'id': plugin_id})
    market.configure(store, plugin_id, True)


def api_for(store):
    return TestClient(server.create_app(store=store, api_key='client', management_key='admin'))


def test_capability_manifest_contract_and_single_provider(tmp_path):
    store = Store(tmp_path)
    for hook in ('network', 'onboarding', 'account-policy'):
        item = capability_manifest('cap-' + hook.replace('-', ''), hook)
        market.validate(item)
        with pytest.raises(ValueError, match='Capability plugins do not evaluate'):
            market.simulate(item, {})
        bad = {**item, 'when': {'alias': {'const': 'x'}}}
        with pytest.raises(ValueError):
            market.validate(bad)
    install_enabled(store, 'cap-network', 'network')
    market.install(store, {'manifest': capability_manifest('cap-network-two', 'network')})
    with pytest.raises(ValueError, match='already provides this capability'):
        market.configure(store, 'cap-network-two', True)
    # Request and usage plugins still coexist normally.
    market.install(store, {'id': 'failed-turns'})
    market.install(store, {'id': 'usage-gaps'})
    market.configure(store, 'failed-turns', True)
    market.configure(store, 'usage-gaps', True)


def test_deployments_require_policy_plugin_and_validate_features(tmp_path):
    store = Store(tmp_path)
    store.add_account('a', 'codex')
    with pytest.raises(ValueError, match='Plugin is not installed'):
        market.deployments(store, 'missing')
    install_enabled(store, 'policy', 'account-policy')
    with pytest.raises(ValueError, match='subset'):
        market.deploy(store, 'policy', 'a', ['unknown'])
    with pytest.raises(ValueError, match='non-empty'):
        market.deploy(store, 'policy', 'a', [])
    with pytest.raises(ValueError, match='Account does not exist'):
        market.deploy(store, 'policy', 'missing', ['auto_reset'])
    assert market.deploy(store, 'policy', 'a', ['auto_reset', 'auth_review'])['features'] == [
        'auto_reset', 'auth_review']
    with api_for(store) as api:
        api.headers.update(ADMIN)
        listed = api.get(f'{PLUGINS}/policy/deployments').json()
        assert listed['features'] == ['auto_reset', 'auth_review']
        assert listed['data'] == [{'account_id': 'a', 'features': ['auto_reset', 'auth_review'],
                                   'updated': listed['data'][0]['updated']}]
        response = api.post(f'{PLUGINS}/policy/deployments', json={'account_id': 'a', 'features': ['auth_review']})
        assert response.status_code == 200 and response.json()['features'] == ['auth_review']
        assert api.delete(f'{PLUGINS}/policy/deployments/a').status_code == 200
        assert api.get(f'{PLUGINS}/policy/deployments').json()['data'] == []
    market.deploy(store, 'policy', 'a', ['auto_reset'])
    market.configure(store, 'policy', False)
    with pytest.raises(ValueError, match='No enabled plugin'):
        market.assign_by_hook(store, 'account-policy', 'a', ['auth_review'])
    market.install(store, {'manifest': {**capability_manifest('policy', 'account-policy'), 'version': '1.1.0'}})
    assert market.deployments(store, 'policy')['data'][0]['features'] == ['auto_reset']
    market.uninstall(store, 'policy')
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM plugin_accounts').fetchone()[0] == 0


def test_account_policy_auto_reset_and_auth_review(tmp_path, monkeypatch):
    store = Store(tmp_path)
    for name in ('low', 'exact', 'nocredits', 'invalid', 'transient'):
        (tmp_path / name).mkdir()
        store.add_account(name, 'codex', str(tmp_path / name))
    store.route('model', 'low', 'native')
    store.route('model', 'invalid', 'native')
    install_enabled(store, 'reset-guard', 'account-policy')
    for name, features in (
        ('low', ['auto_reset']), ('exact', ['auto_reset']), ('nocredits', ['auto_reset']),
        ('invalid', ['auth_review']), ('transient', ['auth_review']),
    ):
        market.deploy(store, 'reset-guard', name, features)

    reset_ready = {'low': False}
    consumed = []
    auth_checks = []

    def quota_for(account):
        values = {
            'low': (40 if not reset_ready['low'] else 100, 2, 2000000000),
            'exact': (50, 1, 2000000000),
            'nocredits': (10, 0, 2000000000),
        }
        remaining, credits, resets_at = values[account.id]
        return {'source': 'codex:account/rateLimits/read', 'status': 'known', 'checked_at': time.time(),
                'reset_credits_available': credits, 'provider_reset_supported': True,
                'windows': [
                    {'id': 'codex/primary', 'name': 'codex / primary', 'remaining_percent': 80,
                     'used_percent': 20, 'resets_at': resets_at - 9000, 'duration_minutes': 300, 'scope': 'account'},
                    {'id': 'codex/secondary', 'name': 'codex / secondary', 'remaining_percent': remaining,
                     'used_percent': 100 - remaining, 'resets_at': resets_at, 'duration_minutes': 10080,
                     'scope': 'account'},
                ]}

    async def fake_query(account):
        return quota_for(account)

    async def fake_check(account):
        auth_checks.append(account.id)
        if account.id == 'invalid':
            return {'status': 'error', 'error': {'code': 'official_login_required'}}
        if account.id == 'transient':
            raise OSError('temporary native failure')
        return {'status': 'authenticated'}

    async def fake_consume(account, *, store, idempotency_key, reserve):
        assert reserve(await policies.query_account_quota(account))
        consumed.append((account.id, idempotency_key))
        reset_ready['low'] = True
        return {'outcome': 'reset', 'attempted': True}

    monkeypatch.setattr(policies, 'query_account_quota', fake_query)
    monkeypatch.setattr(policies, 'check_account', fake_check)
    monkeypatch.setattr(provider_reset, 'consume_reset', fake_consume)

    with api_for(store) as api:
        api.headers.update(ADMIN)
        first = api.post(f'{PLUGINS}/reset-guard/run').json()
        assert first['accounts'] == 5
        assert len(consumed) == 1 and consumed[0][0] == 'low'
        assert consumed[0][1] == str(policies.uuid.uuid5(
            policies.uuid.NAMESPACE_URL,
            'cliweave:account-policy:reset-guard:low:codex/secondary:2000000000'))
        actions = {(row['account_id'], row['feature']): row for row in first['actions']}
        assert actions[('low', 'auto_reset')]['outcome'] == 'reset'
        assert actions[('low', 'auto_reset')]['weekly_remaining_after'] == [100]
        assert actions[('exact', 'auto_reset')]['action'] == 'above_threshold'
        assert actions[('nocredits', 'auto_reset')]['action'] == 'no_credits'
        assert actions[('invalid', 'auth_review')]['action'] == 'review_required'
        assert actions[('transient', 'auth_review')]['action'] == 'check_error'
        assert store.account('invalid').id == 'invalid'
        rows = {row['id']: row for row in store.accounts()}
        assert rows['low']['quota']['windows'][1]['remaining_percent'] == 100

        second = api.post(f'{PLUGINS}/reset-guard/run').json()
        assert len(consumed) == 1 and not any(row['account_id'] == 'low' and row['action'] == 'reset_consumed'
                                               for row in second['actions'])
        assert auth_checks.count('invalid') == 2
        assert store.account('invalid').id == 'invalid'
        assert any(row['account_id'] == 'invalid' for row in store.routes())
        assert store.account('transient').id == 'transient'

        # A new weekly window can consume another credit with a different idempotency key.
        reset_ready['low'] = False
        quota_for_original = quota_for

        def quota_new_window(account):
            value = quota_for_original(account)
            if account.id == 'low':
                value['windows'][1]['resets_at'] = 2000600000
            return value

        monkeypatch.setattr(policies, 'query_account_quota', lambda account: asyncio.sleep(0, quota_new_window(account)))
        third = api.post(f'{PLUGINS}/reset-guard/run').json()
        assert len(consumed) == 2 and consumed[1][1] != consumed[0][1]
        assert any(row['account_id'] == 'low' and row.get('outcome') == 'reset' for row in third['actions'])

        market.configure(store, 'reset-guard', False)
        assert api.post(f'{PLUGINS}/reset-guard/run').status_code == 400


def test_policy_reservation_and_revalidation(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.add_account('one', 'codex', str(tmp_path))
    market.install(store, {'id': 'weekly-guard'})
    market.configure(store, 'weekly-guard', True)
    market.deploy(store, 'weekly-guard', 'one', ['auto_reset'])
    window = {'id': 'codex/secondary', 'scope': 'account', 'duration_minutes': 10080,
              'remaining_percent': 49, 'resets_at': int(time.time()) + 600}
    quota = {'status': 'known', 'checked_at': time.time(), 'windows': [window], 'reset_credits_available': 1}
    for change in ({'duration_minutes': 300}, {'scope': 'meter'}, {'remaining_percent': -1},
                   {'remaining_percent': False}, {'resets_at': None}, {'resets_at': 1}):
        assert policies.weekly_window({**quota, 'windows': [{**window, **change}]}) is None
    attempts = []

    async def fake_query(account):
        return quota

    async def fake_consume(account, *, store, reserve, idempotency_key):
        assert not reserve({**quota, 'windows': [{**window, 'remaining_percent': 50}]})
        if not attempts:
            market.undeploy(store, 'weekly-guard', account.id)
            assert not reserve(quota)
            attempts.append('revoked')
            return {'attempted': False, 'outcome': 'skipped'}
        assert reserve(quota)
        attempts.append('interrupted')
        raise TimeoutError

    monkeypatch.setattr(policies, 'query_account_quota', fake_query)
    monkeypatch.setattr(provider_reset, 'consume_reset', fake_consume)
    def cycle():
        return asyncio.run(policies.run_policy(store, 'weekly-guard'))['actions'][0]
    assert cycle()['outcome'] == 'skipped'
    market.deploy(store, 'weekly-guard', 'one', ['auto_reset'])
    assert cycle()['error'] == 'TimeoutError'
    assert cycle()['outcome'] == 'pending'
    assert attempts == ['revoked', 'interrupted']


def test_reset_lock_and_unverified_credits(tmp_path, monkeypatch):
    store = Store(tmp_path)
    account = store.add_account('one', 'codex', str(tmp_path))
    for summary in ({}, {'availableCount': True}, {'availableCount': 1, 'credits': []},
                    {'availableCount': 1, 'credits': [{'status': 'available', 'id': 'x',
                     'resetType': 'codexRateLimits', 'expiresAt': 1}]}):
        with pytest.raises(provider_reset.ProviderResetError, match='credit'):
            provider_reset._next_credit({'rateLimitResetCredits': summary})

    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()
        async def hold(*args):
            entered.set()
            await release.wait()
        monkeypatch.setattr(provider_reset, '_consume', hold)
        first = asyncio.create_task(provider_reset.consume_reset(account, store=store))
        await asyncio.wait_for(entered.wait(), 2)
        try:
            with pytest.raises(provider_reset.ProviderResetError, match='already in progress'):
                await asyncio.wait_for(provider_reset.consume_reset(account, store=Store(tmp_path)), 2)
        finally:
            release.set()
            await first
    asyncio.run(run())


def test_provider_reset_protocol_and_management_endpoint(tmp_path, monkeypatch):
    store = Store(tmp_path)
    calls = []
    outcomes = []

    class FakeRPC:
        def __init__(self, session, account):
            self.account = account

        async def connect(self):
            return self

        async def close(self):
            calls.append(('close',))

        async def request(self, method, params, timeout=15):
            calls.append((method, params))
            if method == 'account/rateLimits/read':
                return {'rateLimitResetCredits': {'availableCount': outcomes[0], 'credits': [
                    {'id': 'credit-one', 'resetType': 'codexRateLimits', 'status': 'available', 'expiresAt': int(time.time()) + 3600},
                    {'id': 'credit-old', 'status': 'redeemed', 'expiresAt': int(time.time()) + 3600},
                ]}}
            if method == 'account/rateLimitResetCredit/consume':
                assert params['creditId'] == 'credit-one'
                return {'outcome': 'reset', 'attempted': True}
            raise AssertionError(method)

    monkeypatch.setattr(provider_reset, 'prepare_account_session', lambda account, cwd: None)
    monkeypatch.setattr(provider_reset, 'CodexRPC', FakeRPC)
    account = Account('a', 'codex', None)
    outcomes[:] = [1]
    result = asyncio.run(provider_reset.consume_reset(
        account, store=store, idempotency_key='12345678-1234-5678-1234-567812345678'))
    assert result['outcome'] == 'reset'
    consume = [entry for entry in calls if entry[0] == 'account/rateLimitResetCredit/consume']
    assert len(consume) == 1 and consume[0][1]['idempotencyKey'] == '12345678-1234-5678-1234-567812345678'
    calls.clear()
    outcomes[:] = [0]
    result = asyncio.run(provider_reset.consume_reset(account, store=store))
    assert result['outcome'] == 'noCredit'
    assert not any(entry[0] == 'account/rateLimitResetCredit/consume' for entry in calls)
    with pytest.raises(provider_reset.ProviderResetError, match='only for Codex'):
        asyncio.run(provider_reset.consume_reset(Account('c', 'claude', None), store=store))
    with pytest.raises(provider_reset.ProviderResetError, match='UUID'):
        asyncio.run(provider_reset.consume_reset(account, store=store, idempotency_key='not-a-uuid'))

    store = Store(tmp_path)
    store.add_account('a', 'codex')
    async def fake_consume(account, *, store):
        return {'outcome': 'reset', 'attempted': True}
    async def fake_quota(account):
        return {'source': 'codex:account/rateLimits/read', 'status': 'known', 'checked_at': time.time(),
                'windows': [], 'reset_credits_available': 0}
    monkeypatch.setattr('cliweave.provider_reset.consume_reset', fake_consume)
    monkeypatch.setattr('cliweave.management.query_quota', fake_quota)
    with api_for(store) as api:
        api.headers.update(ADMIN)
        assert api.post('/v0/management/accounts/missing/reset-quota', json={}).status_code == 400
        assert api.post('/v0/management/accounts/a/reset-quota', json={'credit': 'x'}).status_code == 400
        response = api.post('/v0/management/accounts/a/reset-quota', json={})
        assert response.status_code == 200
        assert response.json() == {'account_id': 'a', 'outcome': 'reset', 'provider_quota_reset_attempted': True,
                                   'quota_refresh': 'updated'}
        monkeypatch.setattr('cliweave.management.query_quota', lambda account: (_ for _ in ()).throw(OSError('offline')))
        response = api.post('/v0/management/accounts/a/reset-quota', json={})
        assert response.status_code == 200
        assert response.json() == {'account_id': 'a', 'outcome': 'reset', 'provider_quota_reset_attempted': True,
                                   'quota_refresh': 'failed'}
        assert api.get('/v0/management/capabilities').json()['provider_quota_reset_supported'] is True


def test_account_cli_official_reset(tmp_path, monkeypatch, capsys):
    store = Store(tmp_path)
    store.add_account('a', 'codex')
    async def fake_consume(account, *, store):
        assert account.id == 'a'
        return {'outcome': 'nothingToReset', 'attempted': True}
    monkeypatch.setattr('cliweave.provider_reset.consume_reset', fake_consume)
    code = main(['account', '--home', str(tmp_path), 'reset-quota', 'a'])
    output = json.loads(capsys.readouterr().out)
    assert code == 0 and output['outcome'] == 'nothingToReset'
    # Local reset commands remain distinct and never claim provider quota reset.
    assert main(['account', '--home', str(tmp_path), 'reset-state', 'a']) == 0
    assert json.loads(capsys.readouterr().out)['provider_limits_reset'] is False


def test_onboarding_status_is_loopback_and_sanitized(tmp_path, monkeypatch):
    store = Store(tmp_path)
    with api_for(store) as api:
        api.headers.update(ADMIN)
        assert api.get('/v0/management/onboarding/status').status_code == 409
        install_enabled(store, 'login-machine', 'onboarding')
        status = {'jobs': [{'email': 'private@invalid'}], 'running': False, 'counts': {'ok': 2, 'bad': 'text', 'private': 42},
                  'sms': {'api_key': 'SECRET'}, 'cliweave': {'home': '/private'}}
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != '/api/status':
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = json.dumps(status).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv('CLIWEAVE_LOGIN_MACHINE_URL', f'http://127.0.0.1:{httpd.server_port}')
            result = api.get('/v0/management/onboarding/status').json()
            assert result['available'] is True and result['running'] is False
            assert result['counts'] == {'ok': 2}
            text = json.dumps(result)
            assert all(secret not in text for secret in ('private', 'SECRET', '/private', 'jobs'))
            run = api.post(f'{PLUGINS}/login-machine/run')
            assert run.status_code == 200 and run.json()['available'] is True
            monkeypatch.setenv('CLIWEAVE_LOGIN_MACHINE_URL', 'http://example.invalid:18765')
            assert api.get('/v0/management/onboarding/status').status_code == 400
            monkeypatch.setenv('CLIWEAVE_LOGIN_MACHINE_URL', 'http://127.0.0.1:1')
            unavailable = api.get('/v0/management/onboarding/status').json()
            assert unavailable['available'] is False and unavailable['error'] == 'login_machine_unreachable'
        finally:
            httpd.shutdown()
            httpd.server_close()



def fake_signin(api, monkeypatch):
    signin = api.app.state.codex_signin
    rows = {}
    class FakeRPC:
        def __init__(self):
            self.notifications = asyncio.Queue()
        async def request(self, *args, **kwargs):
            return None
        async def close(self):
            return None
    async def start(account=None):
        sid = f'sid-{len(rows) + 1}'
        row = SimpleNamespace(id=sid, login_id='synthetic-login', phase='waiting', error=None,
                              task=None, rpc=FakeRPC())
        row.public = lambda: {'id': sid, 'phase': row.phase, 'error': row.error}
        rows[sid] = row
        signin.sessions[sid] = row
        return {'id': sid, 'authorization_url': 'https://auth.openai.com/test'}
    monkeypatch.setattr(signin, 'start', start)
    return rows


def signin_path(account_id, session_id):
    return f'/v0/management/accounts/{account_id}/login/{session_id}'


def test_login_success_auto_deploys_weekly_guard(tmp_path, monkeypatch):
    store = Store(tmp_path)
    install_catalog_enabled(store, 'weekly-guard')
    with api_for(store) as api:
        api.headers.update(ADMIN)
        assert api.post('/v0/management/accounts', json={'id': 'new', 'provider': 'codex', 'isolated': True}).status_code == 200
        rows = fake_signin(api, monkeypatch)
        started = api.post('/v0/management/accounts/new/login', json={})
        assert started.status_code == 200
        path = signin_path('new', started.json()['id'])
        waiting = api.get(path).json()
        assert waiting == {'phase': 'waiting', 'error': None}
        assert market.deployed(store, 'weekly-guard') == {}
        rows[started.json()['id']].phase = 'authenticated'
        confirmed = api.get(path).json()
        assert confirmed['phase'] == 'authenticated'
        assert confirmed['policy_deployment'] == {
            'status': 'deployed', 'deployed': True, 'plugin_id': 'weekly-guard',
            'features': ['auto_reset', 'auth_review']}
        assert market.deployed(store, 'weekly-guard') == {'new': ['auth_review', 'auto_reset']}
        # Repeated reads stay idempotent and do not overwrite a later manual choice.
        market.deploy(store, 'weekly-guard', 'new', ['auth_review'])
        assert api.get(path).json()['policy_deployment']['status'] == 'deployed'
        assert market.deployed(store, 'weekly-guard') == {'new': ['auth_review']}


def test_login_without_enabled_policy_reports_not_deployed(tmp_path, monkeypatch):
    store = Store(tmp_path)
    market.install(store, {'id': 'weekly-guard'})
    with api_for(store) as api:
        api.headers.update(ADMIN)
        assert api.post('/v0/management/accounts', json={'id': 'new', 'provider': 'codex', 'isolated': True}).status_code == 200
        rows = fake_signin(api, monkeypatch)
        started = api.post('/v0/management/accounts/new/login', json={})
        path = signin_path('new', started.json()['id'])
        rows[started.json()['id']].phase = 'authenticated'
        result = api.get(path)
        assert result.status_code == 200
        assert result.json()['phase'] == 'authenticated'
        assert result.json()['policy_deployment'] == {
            'status': 'plugin_disabled', 'deployed': False, 'reason': 'No account-policy plugin is enabled'}
        assert market.deployments(store, 'weekly-guard')['data'] == []


def test_login_success_reports_policy_deployment_failure_separately(tmp_path, monkeypatch):
    store = Store(tmp_path)
    install_catalog_enabled(store, 'weekly-guard')
    def fail_deploy(*args, **kwargs):
        raise RuntimeError('storage unavailable')
    monkeypatch.setattr(market, 'deploy', fail_deploy)
    with api_for(store) as api:
        api.headers.update(ADMIN)
        assert api.post('/v0/management/accounts', json={'id': 'new', 'provider': 'codex', 'isolated': True}).status_code == 200
        rows = fake_signin(api, monkeypatch)
        started = api.post('/v0/management/accounts/new/login', json={})
        path = signin_path('new', started.json()['id'])
        rows[started.json()['id']].phase = 'authenticated'
        result = api.get(path)
        assert result.status_code == 200
        assert result.json()['phase'] == 'authenticated'
        assert result.json()['policy_deployment'] == {
            'status': 'failed', 'deployed': False, 'error': 'RuntimeError'}


@pytest.mark.parametrize('phase', ['failed', 'expired', 'cancelled'])
def test_login_not_confirmed_never_auto_deploys(tmp_path, monkeypatch, phase):
    store = Store(tmp_path)
    install_catalog_enabled(store, 'weekly-guard')
    with api_for(store) as api:
        api.headers.update(ADMIN)
        assert api.post('/v0/management/accounts', json={'id': 'new', 'provider': 'codex', 'isolated': True}).status_code == 200
        rows = fake_signin(api, monkeypatch)
        started = api.post('/v0/management/accounts/new/login', json={})
        path = signin_path('new', started.json()['id'])
        rows[started.json()['id']].phase = phase
        result = api.get(path)
        assert result.status_code == 200
        assert result.json()['phase'] == phase
        assert 'policy_deployment' not in result.json()
        assert market.deployed(store, 'weekly-guard') == {}


def test_login_cancel_before_confirmation_never_auto_deploys(tmp_path, monkeypatch):
    store = Store(tmp_path)
    install_catalog_enabled(store, 'weekly-guard')
    with api_for(store) as api:
        api.headers.update(ADMIN)
        assert api.post('/v0/management/accounts', json={'id': 'new', 'provider': 'codex', 'isolated': True}).status_code == 200
        fake_signin(api, monkeypatch)
        started = api.post('/v0/management/accounts/new/login', json={})
        path = signin_path('new', started.json()['id'])
        cancelled = api.delete(path)
        assert cancelled.status_code == 200 and cancelled.json()['phase'] == 'cancelled'
        assert market.deployed(store, 'weekly-guard') == {}


def test_policy_report_is_read_only_and_separate_from_running(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.add_account('a', 'codex')
    install_catalog_enabled(store, 'weekly-guard')
    market.deploy(store, 'weekly-guard', 'a', ['auth_review'])
    checks = []
    async def review(account):
        checks.append(account.id)
        return {'status': 'error'}
    async def no_reset(*args, **kwargs):
        raise AssertionError('report read must not redeem resets')
    monkeypatch.setattr(policies, 'check_account', review)
    monkeypatch.setattr(policies, '_reset', no_reset)
    with api_for(store) as api:
        api.headers.update(ADMIN)
        assert api.get(f'{PLUGINS}/missing/report').status_code == 400
        market.install(store, {'id': 'failed-turns'})
        assert api.get(f'{PLUGINS}/failed-turns/report').status_code == 400
        empty = api.get(f'{PLUGINS}/weekly-guard/report')
        assert empty.status_code == 200
        assert empty.json() == {'plugin_id': 'weekly-guard', 'ran': False, 'report': None}
        assert checks == []
        ran = api.post(f'{PLUGINS}/weekly-guard/run')
        assert ran.status_code == 200 and checks == ['a']
        report = api.get(f'{PLUGINS}/weekly-guard/report').json()
        assert report['ran'] is True
        assert report['report']['accounts'] == 1
        assert report['report']['actions'] == [
            {'account_id': 'a', 'feature': 'auth_review', 'action': 'review_required'}]
        checked_at = report['report']['checked_at']
        again = api.get(f'{PLUGINS}/weekly-guard/report').json()
        assert again['report']['checked_at'] == checked_at and checks == ['a']

def test_cli_assign_and_deploy_hook_assignment(tmp_path, monkeypatch, capsys):
    store = Store(tmp_path)
    store.add_account('new-account', 'codex')
    install_enabled(store, 'reset-guard', 'account-policy')
    def run(*args):
        assert main(['plugin', '--home', str(tmp_path), *args]) == 0
        return json.loads(capsys.readouterr().out)
    assigned = run('assign', 'new-account', '--hook', 'account-policy', '--features', 'auto_reset,auth_review')
    assert assigned['plugin_id'] == 'reset-guard' and assigned['features'] == ['auto_reset', 'auth_review']
    assert run('deployments', 'reset-guard')['data'][0]['features'] == ['auto_reset', 'auth_review']
    undeployed = run('undeploy', 'reset-guard', 'new-account')
    assert undeployed['removed'] is True
    assert run('deployments', 'reset-guard')['data'] == []
    market.uninstall(store, 'reset-guard')
    with pytest.raises(ValueError, match='No enabled plugin'):
        market.assign_by_hook(store, 'account-policy', 'new-account', ['auto_reset'])
