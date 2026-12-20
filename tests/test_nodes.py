"""账号出口的管理边界与真实回环转发，不连接真实订阅或模型。"""
import asyncio
import os
import shutil

import httpx
import pytest

from cliweave import market, nodes
from cliweave.accounts import Store
from cliweave.server import create_app


def enable_network_plugin(store):
    market.install(store, {'manifest': {
        'api_version': '1', 'id': 'test-egress', 'version': '1.0.0', 'name': 'Test egress',
        'author': 'tests', 'license': 'MIT', 'description': 'Synthetic egress capability fixture.',
        'hook': 'network'}})
    market.configure(store, 'test-egress', True)


SAMPLE = b'''
external-controller: 0.0.0.0:9090
rules: [DIRECT]
proxies:
  - {name: East, type: http, server: east.invalid, port: 443, password: PRIVATE}
  - {name: West, type: ss, server: west.invalid, port: 8080, password: PRIVATE, cipher: aes-256-gcm}
  - {name: Bad, type: direct}
  - {name: Chained, type: http, server: foo.invalid, port: 443, dialer-proxy: DIRECT}
'''


def test_node_import_and_binding(tmp_path, monkeypatch):
    store = Store(tmp_path)
    app = create_app(store=store, api_key='client', management_key='admin')
    monkeypatch.setattr(nodes, '_binary', lambda: 'mihomo')
    monkeypatch.setattr(nodes, '_download', lambda url: SAMPLE)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://localhost/v0/management/') as api:
            assert (await api.post('nodes', headers={'x-api-key': 'client'})).status_code == 401
            api.headers['x-api-key'] = 'admin'
            assert (await api.get('nodes')).status_code == 409
            request = {'url': 'https://example.invalid/feed?token=SECRET'}
            assert (await api.post('nodes', json=request)).status_code == 409
            enable_network_plugin(store)
            response = await api.post('nodes', json=request)
            east, west = response.json()['data']
            assert east['name'] == 'East' and west['name'] == 'West'
            assert set(east) == set(west) == {'id', 'name'}
            assert (await api.post('nodes', json=request)).json() == (await api.get('nodes')).json() == response.json()
            account = {'provider': 'codex', 'id': 'one', 'isolated': True, 'node_id': 'missing'}
            assert (await api.post('accounts', json=account)).status_code == 400
            assert not store.accounts() and not (store.home / 'profiles/one').exists()
            account['node_id'] = east['id']
            assert (await api.post('accounts', json=account)).status_code == 200
            store.route('demo', 'one', 'model')
            original = store.select('demo')
            assert 'east.invalid' in original.account.node_config
            assert 'rules' not in original.account.node_config
            assert (await api.patch('accounts/one', json={'node_id': 'missing', 'label': 'rollback'})).status_code == 400
            assert (await api.delete('nodes/' + east['id'])).status_code == 400
            assert (await api.patch('accounts/one', json={'node_id': west['id']})).status_code == 200
            current = Store(tmp_path).select('demo', required=original)
            assert 'west.invalid' in current.account.node_config and 'east.invalid' in original.account.node_config
            assert (await api.get('accounts')).json()['data'][0]['node_name'] == 'West'
            public = response.text + store.export() + repr(current) + (await api.get('accounts')).text
            assert all(s not in public for s in ('SECRET', 'PRIVATE', 'invalid', 'rollback'))
            assert b'SECRET' not in store.path.read_bytes()
            assert (await api.delete('nodes/' + east['id'])).status_code == 200
            assert (await api.patch('accounts/one', json={'node_id': None})).status_code == 200
            assert store.account('one').node_config is None
            assert (await api.delete('nodes/' + west['id'])).status_code == 200
            # Existing bindings are enforced even without the management plugin.
            east, _ = store.import_nodes(nodes.parse_nodes(SAMPLE))
            store.configure_account('one', {'node_id': east['id']})
            market.configure(store, 'test-egress', False)
            assert 'east.invalid' in store.account('one').node_config
            assert 'east.invalid' in store.select('demo').account.node_config
            assert (await api.get('nodes')).status_code == 409
            assert (await api.patch('accounts/one', json={'node_id': east['id']})).status_code == 409
            market.uninstall(store, 'test-egress')
            assert 'east.invalid' in Store(store.path.parent).select('demo').account.node_config
            enable_network_plugin(store)
            assert 'east.invalid' in store.account('one').node_config
    asyncio.run(run())


def test_private_targets_and_unsafe_yaml_are_rejected():
    for url in ('https://127.0.0.1/', 'https://[::1]/', 'http://example.invalid/', 'https://u@host/'):
        with pytest.raises(ValueError) as error:
            nodes._download(url + '?token=SECRET')
        assert 'SECRET' not in str(error.value)
    for data in ('proxies: [&a [*a]]', 'proxies: !!python/object {}', 'SECRET', 'proxies: [{name: SECRET, type: direct}]'):
        with pytest.raises(ValueError) as error:
            nodes.parse_nodes(data)
        assert 'SECRET' not in str(error.value)


def test_fake_ip_uses_loopback_proxy_with_tls_hostname(monkeypatch):
    import io
    from unittest.mock import MagicMock

    monkeypatch.setattr(nodes.socket, 'getaddrinfo', lambda *a, **kw: [(None, None, None, None, ('198.18.0.42', 443))])
    proxy = {}
    monkeypatch.setattr(nodes, 'getproxies_environment', lambda: proxy)
    tls = MagicMock()
    monkeypatch.setattr(nodes.ssl, 'create_default_context', lambda: tls)
    connection = MagicMock()
    monkeypatch.setattr(nodes, 'HTTPConnection', lambda *a, **kw: connection)
    result = io.BytesIO(SAMPLE)
    result.status = 200
    connection.getresponse.return_value = result
    url = 'https://example.invalid/subscribe?token=SECRET'
    with pytest.raises(ValueError):
        nodes._download(url)
    proxy['https'] = 'http://127.0.0.1:7890'
    with pytest.raises(ValueError):
        nodes._download('https://198.18.0.42/')
    assert nodes._download(url) == SAMPLE
    connection.set_tunnel.assert_called_once_with('example.invalid', 443)
    assert tls.wrap_socket.call_args.kwargs['server_hostname'] == 'example.invalid'
    assert connection.request.call_args.args == ('GET', '/subscribe?token=SECRET')


def test_unavailable_node_never_inherits_global_proxy(tmp_path, monkeypatch):
    store = Store(tmp_path)
    enable_network_plugin(store)
    east, _ = store.import_nodes(nodes.parse_nodes(SAMPLE))
    account = store.add_account('one', 'agy', node_id=east['id'])
    default = store.add_account('two', 'claude')
    monkeypatch.setenv('PATH', '')

    async def run():
        async with nodes.node_environment(default) as env:
            assert env == {}
        with pytest.raises(ValueError, match='mihomo'):
            async with nodes.node_environment(account):
                pytest.fail('Must not launch with the inherited proxy')
    asyncio.run(run())


@pytest.mark.skipif(not shutil.which('mihomo'), reason='Requires standalone mihomo')
@pytest.mark.parametrize('loop', ['asyncio', 'uvloop'])
def test_concurrent_native_turns_use_their_own_nodes(tmp_path, monkeypatch, loop):
    from test_rpc_backends import SCRIPT

    # 模拟官方 CLI，通过原生子进程获得的代理环境发起实际 CONNECT。
    probe = '''
import base64, os, urllib.parse, http.client
url = os.environ['HTTPS_PROXY']
assert url == os.environ['http_proxy'] == os.environ['ALL_PROXY'] == os.environ['https_proxy']
assert os.environ['NO_PROXY'] == os.environ['no_proxy'] != '*'
p = urllib.parse.urlsplit(url)
assert p.hostname == '127.0.0.1'
auth = base64.b64encode(f'{p.username}:{p.password}'.encode()).decode()
conn = http.client.HTTPConnection(p.hostname, p.port, timeout=4)
conn.set_tunnel(provider+'.invalid', 443, {'Proxy-Authorization': 'Basic '+auth})
conn.connect()
conn.send(b'test')
assert conn.sock.recv(16).decode() == provider
conn.close()
'''
    monkeypatch.setenv('NO_PROXY', '*')
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    store = Store(tmp_path / 'registry')
    enable_network_plugin(store)
    observations = []

    async def accept(provider, reader, writer):
        try:
            head = await reader.readuntil(b'\r\n\r\n')
            observations.append((provider, head.split()[1]))
            writer.write(b'HTTP/1.1 200 OK\r\n\r\n')
            await writer.drain()
            assert await reader.readexactly(4) == b'test'
            writer.write(provider.encode())
            await writer.drain()
        finally:
            writer.close()

    async def run():
        from contextlib import AsyncExitStack
        from functools import partial

        app = create_app(store=store, api_key='client', management_key='admin', timeout=10)
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(app.router.lifespan_context(app))
            for provider in ('codex', 'agy'):
                server = await asyncio.start_server(partial(accept, provider), '127.0.0.1', 0)
                await stack.enter_async_context(server)
                node, = store.import_nodes([{'type': 'http', 'name': provider, 'server': '127.0.0.1',
                                              'port': server.sockets[0].getsockname()[1]}])
                store.add_account(provider, provider, node_id=node['id'])
                store.route(provider, provider, 'fixture')
                script = tmp_path / provider
                script.write_text('#!/usr/bin/env python3\n' + SCRIPT.replace('provider,mode=sys.argv[1:3]',
                                  f'provider,mode={provider!r},"text"\n' + probe))
                script.chmod(0o700)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://localhost') as api:
                results = await asyncio.gather(*(api.post('/v1/responses', headers={'x-api-key': 'client'},
                    json={'model': name, 'input': 'test'}) for name in ('codex', 'agy')))
                for response in results:
                    assert response.status_code == 200, response.text
                    assert response.json()['output'][0]['content'][0]['text'] == 'Done'
            assert sorted(observations) == [('agy', b'agy.invalid:443'), ('codex', b'codex.invalid:443')]
            assert not app.state.sessions and os.environ['NO_PROXY'] == '*'
    runner = asyncio if loop == 'asyncio' else pytest.importorskip('uvloop')
    runner.run(run())


def test_random_pool_selection_and_fingerprint_environment(tmp_path, monkeypatch):
    import contextlib
    import json
    import random as random_module

    store = Store(tmp_path)
    enable_network_plugin(store)
    east, _ = store.import_nodes(nodes.parse_nodes(SAMPLE))
    store.add_account('pool', 'codex', egress_mode='random')
    store.add_account('sticky', 'claude', node_id=east['id'])
    store.route('random-alias', 'pool', 'model')
    store.route('sticky-alias', 'sticky', 'model')

    target = store.select('random-alias')
    assert target.account.egress_mode == 'random'
    east_config = store.account('sticky').node_config
    west_config = json.dumps(nodes.parse_nodes(SAMPLE)[1], sort_keys=True, ensure_ascii=False, allow_nan=False)
    assert set(target.account.node_pool) == {east_config, west_config}
    fixed = store.select('sticky-alias').account
    assert fixed.egress_mode == 'sticky' and fixed.node_pool == ()
    assert nodes.candidate_nodes(fixed) == [east_config]

    nodes._FAILED_NODES.clear()
    nodes._LAST_NODE.clear()
    monkeypatch.setattr(nodes, '_RNG', random_module.Random(1234))
    seen = {nodes.candidate_nodes(target.account)[0] for _ in range(12)}
    assert seen == {east_config, west_config}

    store.import_nodes([{'type': 'http', 'name': 'JP node', 'server': 'jp.invalid', 'port': 443},
                        {'type': 'http', 'name': 'US node', 'server': 'us.invalid', 'port': 443}])
    directory = tmp_path / 'global-pool'
    directory.mkdir()
    store.add_account('global-pool', 'claude', str(directory), egress_mode='random')
    global_account = store.account('global-pool')
    all_seen = set()
    for _ in range(24):
        all_seen.add(nodes._node_name(nodes.candidate_nodes(global_account)[0]))
    assert {'JP node', 'US node'} <= all_seen

    environment = target.account.environment
    for key in ('TZ', 'LANG', 'LC_ALL', 'LANGUAGE'):
        assert environment[key]
    assert environment == target.account.environment
    assert environment['LC_ALL'] == environment['LANG']

    calls = []

    @contextlib.asynccontextmanager
    async def start(binary, config):
        calls.append(config)
        if 'east.invalid' in config:
            raise ValueError('dead node')
        yield {'HTTPS_PROXY': 'http://127.0.0.1:1'}

    class FirstEast:
        @staticmethod
        def shuffle(items):
            items.sort(key=lambda item: 'east.invalid' not in item)

    probes = []
    monkeypatch.setattr(nodes, '_RNG', FirstEast)
    monkeypatch.setattr(nodes, '_start_node_proxy', start)
    monkeypatch.setattr(nodes, '_probe_proxy', lambda url: probes.append(url) or True)
    monkeypatch.setattr(nodes, '_binary', lambda: 'mihomo')

    async def run():
        async with nodes.node_environment(target.account) as env:
            assert env['HTTPS_PROXY'] == 'http://127.0.0.1:1'
        async with nodes.node_environment(target.account) as env:
            assert env['HTTPS_PROXY'] == 'http://127.0.0.1:1'
        assert len(calls) == 3 and 'west.invalid' in calls[-1]

    asyncio.run(run())
    assert probes


def test_cancelled_probe_closes_node_before_returning(monkeypatch):
    import contextlib
    from types import SimpleNamespace

    closed = []

    @contextlib.asynccontextmanager
    async def start(binary, config):
        try:
            yield {'HTTPS_PROXY': 'http://127.0.0.1:1'}
        finally:
            closed.append(config)

    async def cancel(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(nodes, '_binary', lambda: 'mihomo')
    monkeypatch.setattr(nodes, '_start_node_proxy', start)
    monkeypatch.setattr(asyncio, 'to_thread', cancel)

    async def run():
        account = SimpleNamespace(id='fixture', egress_mode='random', node_pool=('only',))
        with pytest.raises(asyncio.CancelledError):
            async with nodes.node_environment(account):
                pytest.fail('A cancelled probe cannot admit a native session')
        assert closed == ['only']

    asyncio.run(run())


def test_egress_mode_management_api(tmp_path, monkeypatch):
    store = Store(tmp_path)
    app = create_app(store=store, api_key='client', management_key='admin')
    monkeypatch.setattr(nodes, '_binary', lambda: 'mihomo')
    monkeypatch.setattr(nodes, '_download', lambda url: SAMPLE)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://localhost/v0/management/') as api:
            api.headers['x-api-key'] = 'admin'
            request = {'id': 'pool', 'provider': 'codex', 'isolated': True, 'egress_mode': 'random'}
            assert (await api.post('accounts', json=request)).status_code == 409
            enable_network_plugin(store)
            assert (await api.post('nodes', json={'url': 'https://example.invalid/feed'})).status_code == 200
            assert (await api.post('accounts', json=request)).status_code == 200
            created = next(row for row in (await api.get('accounts')).json()['data'] if row['id'] == 'pool')
            assert created['egress_mode'] == 'random'
            assert (await api.patch('accounts/pool', json={'egress_mode': 'invalid'})).status_code == 400
            assert (await api.patch('accounts/pool', json={'egress_mode': 'sticky'})).status_code == 200
            assert store.account('pool').egress_mode == 'sticky'

    asyncio.run(run())


def test_subscription_information_rows_are_not_nodes():
    data = '''proxies:
  - {name: "剩余流量：1 GB", type: ss, server: "127.0.0.1", port: 1111, cipher: aes-128-gcm, password: x}
  - {name: "Real", type: ss, server: "real.invalid", port: 8080, cipher: aes-256-gcm, password: x}
'''.encode()
    assert [row['name'] for row in nodes.parse_nodes(data)] == ['Real']
