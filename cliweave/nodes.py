"""Import Clash node snapshots; never execute a subscription's rules or global settings."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import secrets
import shutil
import socket
import tempfile
import ssl
from http.client import HTTPConnection, HTTPException
from urllib.request import getproxies_environment
from urllib.parse import urlsplit

MAX_BYTES = 2 * 1024 * 1024
PROTOCOLS = {'http', 'socks5', 'ss', 'ssr', 'vmess', 'vless', 'trojan', 'hysteria', 'hysteria2', 'tuic', 'snell'}


def _download(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme != 'https' or not parts.hostname or parts.username is not None
                or parts.port not in (None, 443) or parts.fragment or '\\' in url
                or any(ord(c) <= 32 for c in url)):
            raise ValueError
        host = parts.hostname.encode('idna').decode('ascii')
        addresses = [ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
        endpoint = urlsplit(getproxies_environment().get('https', ''))
        if addresses and all(ip.is_global and not ip.is_multicast for ip in addresses):
            address = str(min(addresses, key=lambda ip: ip.version))
        elif (endpoint.hostname in {'127.0.0.1', '::1'} and addresses
              and all(ip in ipaddress.ip_network('198.18.0.0/16') for ip in addresses)
              and '.' in host and host[-1].isalpha() and all(c.isalnum() or c in '.-' for c in host)):
            address = host
        else:
            raise ValueError
        if endpoint.geturl():
            if endpoint.scheme != 'http' or not endpoint.hostname or endpoint.username is not None:
                raise ValueError
            connection = HTTPConnection(endpoint.hostname, endpoint.port, timeout=12)
            connection.set_tunnel(address, 443)
        else:
            connection = HTTPConnection(address, 443, timeout=12)
        with contextlib.closing(connection):
            connection.connect()
            connection.sock = ssl.create_default_context().wrap_socket(connection.sock, server_hostname=host)
            path = parts.path or '/'
            if parts.query:
                path += '?' + parts.query
            connection.request('GET', path, headers={'Host': parts.netloc, 'User-Agent': 'clash.meta',
                                                    'Accept-Encoding': 'identity', 'Connection': 'close'})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ValueError
                data = response.read(MAX_BYTES + 1)
    except (OSError, ValueError, HTTPException):
        raise ValueError('Cannot fetch subscription. Use a public HTTPS URL on port 443 without redirects.') from None
    if len(data) > MAX_BYTES:
        raise ValueError('Subscription exceeds 2 MiB')
    return data


def parse_nodes(data):
    import yaml

    class Loader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            if self.check_event(yaml.AliasEvent):
                raise ValueError
            return super().compose_node(parent, index)

    try:
        document = yaml.load(data, Loader=Loader)
        rows = document.get('proxies') if isinstance(document, dict) else None
        if not isinstance(rows, list) or not 1 <= len(rows) <= 1000:
            raise ValueError
        nodes = []
        for row in rows:
            if not isinstance(row, dict) or row.get('type') not in PROTOCOLS:
                continue
            name = row.get('name')
            port = str(row.get('port'))
            if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 200 or '://' in name
                    or any(ord(c) < 32 for c in name) or 'token=' in name.lower()
                    or not isinstance(row.get('server'), str) or not row['server']
                    or not port.isdecimal() or len(port) > 5 or not 1 <= int(port) <= 65535):
                continue
            if any(not isinstance(k, str) or k != k.lower() or k in {
                'dialer-proxy', 'certificate', 'private-key', 'interface-name', 'routing-mark', 'ca', 'ca-str'
            } for k in row):
                continue
            json.dumps(row, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
            nodes.append(row)
        if not nodes:
            raise ValueError
        return nodes
    except (yaml.YAMLError, ValueError, TypeError, OverflowError, RecursionError):
        raise ValueError('No usable nodes. Request a Clash YAML subscription with a proxies list (no YAML aliases).') from None


def _binary():
    binary = shutil.which('mihomo')
    if not binary:
        raise ValueError('Install mihomo on the service PATH to use proxy nodes')
    return binary


def subscription(url):
    if not isinstance(url, str) or not 1 <= len(url) <= 8192:
        raise ValueError('Enter a subscription URL')
    _binary()
    return parse_nodes(_download(url))


@contextlib.asynccontextmanager
async def node_environment(account):
    config = account.node_config if account else None
    if config is None:
        yield {}
        return
    binary = _binary()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    password = secrets.token_hex(16)
    settings = {'port': port, 'allow-lan': False, 'authentication': [f'local:{password}'],
                'proxies': [{**json.loads(config), 'name': 'selected'}], 'rules': ['MATCH,selected']}
    with tempfile.TemporaryDirectory(prefix='cliweave-node-') as directory:
        process = await asyncio.create_subprocess_exec(
            binary, '-d', directory, '-f', '/dev/stdin', cwd=directory,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={'HOME': directory, 'PATH': '/usr/bin:/bin'}, start_new_session=True)
        drain = None
        try:
            async with asyncio.timeout(5):
                process.stdin.write(json.dumps(settings).encode())
                process.stdin.close()
                ready = f'HTTP proxy listening at: 127.0.0.1:{port}'.encode()
                while line := await process.stdout.readline():
                    if ready in line:
                        break
                else:
                    raise ValueError('Cannot start the selected node. Check its configuration and mihomo version.')
            async def discard_logs():
                while await process.stdout.read(65536):
                    pass
            drain = asyncio.create_task(discard_logs())
            url = f'http://local:{password}@127.0.0.1:{port}'
            env = dict.fromkeys(('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'), url)
            env['NO_PROXY'] = '127.0.0.1,localhost,::1'
            yield {**env, **{key.lower(): value for key, value in env.items()}}
        finally:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            if drain:
                await drain
            else:
                await process.stdout.read()
            await process.wait()
