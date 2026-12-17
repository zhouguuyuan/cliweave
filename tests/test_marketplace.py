"""Marketplace lifecycle and the two event boundaries, with no provider traffic."""
import json

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from cliweave import market, server
from cliweave.accounts import Store
from cliweave.cli import main
from test_server import FakeSession, tool_body


PLUGINS = '/v0/management/plugins'
ADMIN = {'x-api-key': 'admin'}
CLIENT = {'x-api-key': 'client'}


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path)
    db.add_account('test', 'claude')
    db.route('official-alias', 'test', 'model')
    return db


@pytest.fixture
def api(store, monkeypatch):
    monkeypatch.setattr(server, 'ClaudeBridgeSession', FakeSession)
    monkeypatch.setattr(FakeSession, 'instances', [])
    monkeypatch.setattr(FakeSession, 'mode', 'text')
    with TestClient(server.create_app(store=store, api_key='client', management_key='admin')) as client:
        yield client


def test_registry():
    Draft202012Validator.check_schema(market.SCHEMA)
    items = market.catalog()
    assert set(items) >= {'failed-turns', 'usage-gaps', 'text-only', 'output-limit'}
    assert all(m['license'] == 'MIT' for m in items.values())
    assert market.simulate(items['failed-turns'], {'outcome': 'start_failed'})
    assert not market.simulate(items['output-limit'], {'max_tokens': 8192})
    with pytest.raises(ValueError):
        market.simulate(items['output-limit'], {'alias': 'foo'})


@pytest.mark.parametrize('patch', [
    {'api_version': '2'}, {'version': '1.0'}, {'id': '../escape'}, {'id': 'valid\n'},
    {'license': 'Proprietary'}, {'entry': 'execute.py'}, {'name': 'A' * 17000},
    {'when': {}}, {'when': {'prompt': {'const': 'abc'}}}, {'when': {'outcome': {'const': 'success'}}},
    {'when': {'max_tokens': {'minimum': True}}}, {'when': {'alias': {'pattern': '.*'}}},
    {'when': {'stream': {'$ref': 'https://example.invalid'}}}, {'when': {'stream': {'const': 1}}},
])
def test_untrusted_manifest_rejected(api, patch):
    item = {**market.catalog()['text-only'], 'id': 'example', **patch}
    response = api.post(PLUGINS, json={'manifest': item}, headers=ADMIN)
    assert response.status_code == 400
    assert not any(row['installed'] for row in api.get(PLUGINS, headers=ADMIN).json()['data'])


def test_permissions_and_local_lifecycle(api, store, tmp_path):
    path = PLUGINS + '/example'
    item = {**market.catalog()['text-only'], 'id': 'example'}
    for headers in ({}, CLIENT):
        assert api.get(PLUGINS, headers=headers).status_code == 401
        assert api.post(PLUGINS, json={'manifest': item}, headers=headers).status_code == 401
        assert api.post(path + '/run', headers=headers).status_code == 401
    api.headers.update(ADMIN)
    assert api.post(PLUGINS, json={'manifest': market.catalog()['text-only']}).status_code == 400
    assert api.post(PLUGINS, json={'id': 'unlisted'}).status_code == 400
    assert api.post(PLUGINS, json={'manifest': item}).json()['enabled'] is False
    assert api.post(PLUGINS, json={'manifest': item}).status_code == 400
    for bad in (1, None, 'yes'):
        assert api.patch(path, json={'version': '1.0.0', 'enabled': bad}).status_code == 400
    assert api.patch(path, json={'version': '1.0.0', 'enabled': True}).status_code == 200
    assert api.post(path + '/run').status_code == 400
    item['version'] = '1.1.0'
    assert api.post(PLUGINS, json={'manifest': item}).status_code == 400
    assert api.patch(path, json={'version': '1.0.0', 'enabled': False}).status_code == 200
    assert api.post(PLUGINS, json={'manifest': item}).status_code == 200
    assert api.patch(path, json={'version': '1.0.0', 'enabled': True}).status_code == 400
    local, = [r for r in market.listing(Store(tmp_path)) if r['source'] == 'local']
    assert local['installed'] and not local['enabled'] and local['manifest'] == item
    assert api.delete(path).status_code == 200
    assert not any(row['installed'] for row in market.listing(store))


def test_catalog_update_is_opt_in(store, monkeypatch):
    market.install(store, {'id': 'usage-gaps'})
    next_item = {**market.catalog()['usage-gaps'], 'version': '1.10.0'}
    monkeypatch.setattr(market, 'catalog', lambda: {'usage-gaps': next_item})
    row, = market.listing(store)
    assert row['update'] == next_item and row['manifest']['version'] == '1.0.0'
    market.install(store, {'id': 'usage-gaps'})
    assert market.listing(store)[0]['manifest'] == next_item


@pytest.mark.parametrize('path,fields', [
    ('messages', {'max_tokens': 8193, 'messages': [{'role': 'user', 'content': 'ok'}]}),
    ('responses', {'max_output_tokens': 8193, 'input': 'ok'}),
    ('chat/completions', {'max_completion_tokens': 8193, 'messages': [{'role': 'user', 'content': 'ok'}]}),
])
def test_normalized_request_denied_before_selection(api, store, path, fields):
    assert api.post(PLUGINS, headers=ADMIN, json={'id': 'output-limit'}).status_code == 200
    market.configure(store, 'output-limit', True)
    r = api.post('/v1/' + path, headers=CLIENT, json={'model': 'official-alias', 'stream': True, **fields})
    assert r.status_code == 403 and r.json()['error']['type'] == 'plugin_denied'
    assert not FakeSession.instances and store.routes()[0]['uses'] == 0 and store.statistics() == []
    market.configure(store, 'output-limit', False)
    assert api.post('/v1/' + path, headers=CLIENT, json={'model': 'official-alias', **fields}).status_code == 200


def test_existing_turn_continues_after_policy_change(api, store, monkeypatch):
    monkeypatch.setattr(FakeSession, 'mode', 'tool')
    market.install(store, {'id': 'text-only'})
    body = tool_body()
    start = api.post('/v1/messages', headers=CLIENT, json=body).json()
    market.configure(store, 'text-only', True)
    assert api.post('/v1/messages', headers=CLIENT, json=body).status_code == 403
    body['messages'].extend([{'role': 'assistant', 'content': start['content']},
                             {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': start['content'][0]['id'], 'content': 'ok'}]}])
    assert api.post('/v1/messages', headers=CLIENT, json=body).status_code == 200
    assert len(FakeSession.instances) == 1 and FakeSession.instances[0].sent


def test_usage_plugin_is_read_only_and_preserves_unknown(api, store):
    target = store.select('official-alias')
    store.record(target, 'success', {'input_tokens': 0, 'output_tokens': 0})
    store.record(target, 'failed')
    market.install(store, {'id': 'usage-gaps'})
    path = PLUGINS + '/usage-gaps/run'
    assert api.post(path, headers=ADMIN).status_code == 400
    market.configure(store, 'usage-gaps', True)
    assert api.post(path, headers=ADMIN).json()['total'] == 0
    store.record(target, 'success')
    before = store.statistics()
    assert api.post(path, headers=ADMIN).json() == {'total': 1, 'data': [dict(
        account_id='test', alias='official-alias', outcome='success', count=2, incomplete_usage=True)]}
    assert before == store.statistics()


def test_developer_round_trip(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    def run(*args):
        assert main(['plugin', '--home', 'state', *args]) == 0
        return json.loads(capsys.readouterr().out)
    assert run('schema') == market.SCHEMA
    path = run('init', 'my-plugin')['created']
    assert main(['plugin', 'init', 'my-plugin']) == 2
    assert run('validate', path)['valid']
    assert run('test', path, '{"max_tokens":8193}')['matched']
    assert not (tmp_path / 'state').exists()
    run('install', '--file', path)
    run('enable', 'my-plugin')
    assert any(row['enabled'] for row in run('list'))
    run('disable', 'my-plugin')
    run('uninstall', 'my-plugin')
    assert not any(row['installed'] for row in run('list'))
