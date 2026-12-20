"""Import Clash node snapshots; never execute a subscription's rules or global settings."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import ipaddress
import json
import random
import secrets
import shutil
import socket
import tempfile
import time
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
                    or any(marker in name for marker in ('剩余流量', '距离下次', '套餐到期', '官网地址', '不支持', '请更换'))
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


REGION_PROFILES = {
    "US": (("en_US.UTF-8",), ("America/Phoenix", "America/New_York", "America/Los_Angeles")),
    "JP": (("ja_JP.UTF-8",), ("Asia/Tokyo",)),
    "SG": (("en_SG.UTF-8",), ("Asia/Singapore",)),
    "HK": (("zh_HK.UTF-8",), ("Asia/Hong_Kong",)),
    "TW": (("zh_TW.UTF-8",), ("Asia/Taipei",)),
    "KR": (("ko_KR.UTF-8",), ("Asia/Seoul",)),
    "GB": (("en_GB.UTF-8",), ("Europe/London",)),
    "DE": (("de_DE.UTF-8",), ("Europe/Berlin",)),
}
REGION_KEYWORDS = (
    ("JP", ("日本", "japan", "tokyo", "osaka", "🇯🇵")),
    ("US", ("美国", "united states", "usa", "phoenix", "new york", "los angeles", "san jose", "🇺🇸")),
    ("SG", ("新加坡", "singapore", "🇸🇬")),
    ("HK", ("香港", "hong kong", "hkbn", "🇭🇰")),
    ("TW", ("台湾", "taiwan", "🇹🇼")),
    ("KR", ("韩国", "korea", "seoul", "🇰🇷")),
    ("GB", ("英国", "united kingdom", "london", "🇬🇧")),
    ("DE", ("德国", "germany", "frankfurt", "🇩🇪")),
)
_RNG = random.SystemRandom()
_LAST_NODE = {}
_FAILED_NODES = {}
FAILURE_COOLDOWN = 60.0


def _node_name(config):
    try:
        value = json.loads(config)
    except (TypeError, ValueError):
        return ""
    name = value.get("name") if isinstance(value, dict) else None
    return name if isinstance(name, str) else ""


def detect_region(name):
    lower = name.lower()
    for code, keywords in REGION_KEYWORDS:
        if any(keyword in lower for keyword in keywords):
            return code
    return ""


def fingerprint_region(account):
    """Stable per-account region used for the locale/timezone environment profile."""
    mode = getattr(account, "egress_mode", "sticky") or "sticky"
    node_config = getattr(account, "node_config", None)
    if mode != "random" and node_config:
        region = detect_region(_node_name(node_config))
        if region:
            return region
    if mode == "random":
        pool = getattr(account, "node_pool", ()) or ()
        regions = sorted({region for region in (detect_region(_node_name(config)) for config in pool) if region})
        if regions:
            digest = hashlib.sha256(("cliweave-egress-region:" + account.id).encode()).digest()
            return regions[digest[0] % len(regions)]
    if node_config:
        region = detect_region(_node_name(node_config))
        if region:
            return region
    digest = hashlib.sha256(("cliweave-egress-region:" + account.id).encode()).digest()
    return sorted(REGION_PROFILES)[digest[0] % len(REGION_PROFILES)]


def fingerprint_environment(account):
    """Deterministic locale/timezone environment that keeps one account's device profile stable."""
    region = fingerprint_region(account)
    locales, timezones = REGION_PROFILES[region]
    digest = hashlib.sha256(("cliweave-egress-profile:" + account.id).encode()).digest()
    locale = locales[digest[0] % len(locales)]
    timezone = timezones[digest[1] % len(timezones)]
    language = locale.split("_")[0].split(".")[0]
    return {"TZ": timezone, "LANG": locale, "LC_ALL": locale, "LANGUAGE": language}


def candidate_nodes(account):
    """Ordered node configurations to try for one new native session."""
    mode = getattr(account, "egress_mode", "sticky") or "sticky"
    if mode == "random":
        pool = list(getattr(account, "node_pool", ()) or ())
        if not pool:
            raise ValueError("Random egress requires at least one imported node")
        now = time.monotonic()
        fresh = [config for config in pool if _FAILED_NODES.get(config, 0) <= now]
        stale = [config for config in pool if _FAILED_NODES.get(config, 0) > now]
        _RNG.shuffle(fresh)
        _RNG.shuffle(stale)
        last = _LAST_NODE.get(account.id)
        if len(fresh) > 1 and fresh[0] == last:
            fresh[0], fresh[1] = fresh[1], fresh[0]
        return fresh + stale
    if account.node_config is not None:
        return [account.node_config]
    return []


@contextlib.asynccontextmanager
async def _start_node_proxy(binary, config):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    password = secrets.token_hex(16)
    settings = {'port': port, 'allow-lan': False, 'authentication': [f'local:{password}'],
                'proxies': [{**json.loads(config), 'name': 'selected'}], 'rules': ['MATCH,selected']}
    with tempfile.TemporaryDirectory(prefix='cliweave-node-') as directory:
        # Read fd 0 directly: uvloop uses a socket which cannot be reopened via /dev/stdin.
        process = await asyncio.create_subprocess_exec(
            binary, '-d', directory, '-f', '-', cwd=directory,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={'HOME': directory, 'PATH': '/usr/bin:/bin'}, start_new_session=True)
        stdin, stdout = process.stdin, process.stdout
        assert stdin is not None and stdout is not None
        drain = None
        try:
            async with asyncio.timeout(5):
                if stdin.is_closing():
                    raise ValueError('Mihomo exited before reading the node configuration')
                stdin.write(json.dumps(settings).encode())
                stdin.close()
                ready = f'HTTP proxy listening at: 127.0.0.1:{port}'.encode()
                while line := await stdout.readline():
                    if ready in line:
                        break
                else:
                    raise ValueError('Cannot start the selected node. Check its configuration and mihomo version.')
            async def discard_logs():
                while await stdout.read(65536):
                    pass
            drain = asyncio.create_task(discard_logs())
            url = f'http://local:{password}@127.0.0.1:{port}'
            env: dict[str, str] = dict.fromkeys(('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'), url)
            env['NO_PROXY'] = '127.0.0.1,localhost,::1'
            yield {**env, **{key.lower(): value for key, value in env.items()}}
        finally:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            if drain:
                await drain
            else:
                await stdout.read()
            await process.wait()


def _probe_proxy(proxy_url, timeout=6.0):
    """Check that a freshly started local proxy can reach an HTTPS endpoint."""
    parts = urlsplit(proxy_url)
    if parts.scheme != 'http' or not parts.hostname or not parts.port:
        return False
    headers = {}
    if parts.username is not None:
        credentials = f'{parts.username}:{parts.password or ""}'.encode()
        headers['Proxy-Authorization'] = 'Basic ' + base64.b64encode(credentials).decode()
    connection = HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    try:
        connection.set_tunnel('www.gstatic.com', 443, headers)
        connection.connect()
        connection.sock = ssl.create_default_context().wrap_socket(connection.sock, server_hostname='www.gstatic.com')
        connection.request('GET', '/generate_204', headers={'Host': 'www.gstatic.com', 'Connection': 'close'})
        with connection.getresponse() as response:
            response.read(64)
            return response.status in (200, 204)
    except (OSError, ValueError, HTTPException):
        return False
    finally:
        connection.close()


@contextlib.asynccontextmanager
async def node_environment(account):
    if account is None:
        yield {}
        return
    candidates = candidate_nodes(account)
    if not candidates:
        yield {}
        return
    binary = _binary()
    last_error = None
    for config in candidates:
        proxy = _start_node_proxy(binary, config)
        try:
            environment = await proxy.__aenter__()
        except ValueError as exc:
            last_error = exc
            _FAILED_NODES[config] = time.monotonic() + FAILURE_COOLDOWN
            continue
        try:
            if getattr(account, "egress_mode", "sticky") == "random":
                for attempt in range(2):
                    if attempt:
                        await asyncio.sleep(0.2)
                    if await asyncio.to_thread(_probe_proxy, environment['HTTPS_PROXY']):
                        break
                else:
                    _FAILED_NODES[config] = time.monotonic() + FAILURE_COOLDOWN
                    last_error = ValueError('Selected node did not pass the egress connectivity probe')
                    continue
            _LAST_NODE[account.id] = config
            _FAILED_NODES.pop(config, None)
            yield environment
        finally:
            await proxy.__aexit__(None, None, None)
        return
    raise last_error or ValueError('Cannot start the selected node. Check its configuration and mihomo version.')
