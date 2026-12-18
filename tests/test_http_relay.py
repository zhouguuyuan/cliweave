"""Actual loopback HTTP MCP relay accepting only this process random key."""
import asyncio
import json
import socket
from types import SimpleNamespace

import httpx

from cliweave.bridge import ClaudeBridgeSession
from cliweave.http_relay import HTTPRelay


def test_accepted_callbacks_starting_after_shutdown_reject_input(tmp_path):
    async def run():
        relay = HTTPRelay(str(tmp_path / "relay.sock"))
        await relay.start()
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"))
        await relay.close()
        await session.close()
        # 模拟连接接入后才调度回调：没有任何字节可读，也不应等待读取超时。
        for callback in (relay._http, session._rpc):
            closed = asyncio.Event()
            writer = SimpleNamespace(close=closed.set)
            await asyncio.wait_for(callback(asyncio.StreamReader(), writer), 1)
            assert closed.is_set()
        assert not relay.tasks and not session._tasks and not session._waiters
    asyncio.run(run())


def test_close_aborts_blocked_unix_relay_response():
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"))
        session._native_tools = lambda: [{"name": "Read", "description": "x" * 131072}]
        sender, peer = socket.socketpair()
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        reader, writer = await asyncio.open_unix_connection(sock=sender)
        try:
            peer.sendall(b'{"id":1,"method":"tools/list"}\n')
            handler = asyncio.create_task(session._rpc(reader, writer))
            async with asyncio.timeout(2):
                while not writer.transport.get_write_buffer_size():
                    await asyncio.sleep(0)
                assert handler in session._tasks
                await asyncio.shield(session.close())
                assert handler.cancelled() and not session._tasks
                assert writer.is_closing() and not writer.transport.get_write_buffer_size()
        finally:
            peer.close()
            await session.close()
    asyncio.run(run())


def test_close_interrupts_incomplete_http_connection(tmp_path):
    async def run():
        relay = HTTPRelay(str(tmp_path / "relay.sock"))
        await relay.start()
        reader, writer = await asyncio.open_connection("127.0.0.1", relay.port)
        try:
            # Hold an idle TCP connection open while the handler waits for headers.
            async with asyncio.timeout(2):
                while not relay.tasks:
                    await asyncio.sleep(0)
                await relay.close()
                assert await reader.read() == b"" and not relay.tasks
        finally:
            writer.close()
            await writer.wait_closed()
    asyncio.run(run())


def test_http_mcp_initialization_forwarding_and_auth(tmp_path):
    async def run():
        socket_path = str(tmp_path / "relay.sock")
        received = []
        async def unix(reader, writer):
            row = json.loads(await reader.readline())
            received.append(row)
            writer.write((json.dumps({"jsonrpc": "2.0", "id": row["id"], "result": {"tools": []}}) + "\n").encode())
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        server = await asyncio.start_unix_server(unix, socket_path)
        relay = HTTPRelay(socket_path)
        config = await relay.start()
        headers = {row["name"]: row["value"] for row in config["headers"]}
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
                assert (await client.post(config["url"], json=init)).status_code == 401
                response = await client.post(config["url"], json=init, headers=headers)
                assert response.json()["result"]["protocolVersion"] == "2025-03-26"
                notified = await client.post(config["url"], json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers)
                assert notified.status_code == 202
                tools = await client.post(config["url"], json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=headers)
                assert tools.json()["result"] == {"tools": []}
                assert received[0]["method"] == "tools/list"
                assert (await client.get(config["url"], headers=headers)).status_code == 405
        finally:
            await relay.close()
            server.close()
            await server.wait_closed()
        assert not relay.tasks
    asyncio.run(run())
