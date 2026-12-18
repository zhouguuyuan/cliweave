"""Actual loopback HTTP MCP relay accepting only this process random key."""
import asyncio
import json

import httpx

from cliweave.http_relay import HTTPRelay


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
