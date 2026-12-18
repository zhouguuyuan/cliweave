"""Private loopback Streamable HTTP MCP relay without business tool implementations or credentials."""
from __future__ import annotations

import asyncio
import contextlib
import json
import secrets

from .bridge import LIMIT
from .claude_tool_relay import FORWARDED, handle


class HTTPRelay:
    def __init__(self, socket_path):
        self.socket_path = socket_path
        self.token = secrets.token_urlsafe(32)
        self.server = None
        self.tasks = set()

    async def start(self):
        self.server = await asyncio.start_server(self._http, "127.0.0.1", 0, limit=65536)
        self.port = self.server.sockets[0].getsockname()[1]
        return {"name": "cliweave", "type": "http", "url": f"http://127.0.0.1:{self.port}/mcp",
                "headers": [{"name": "Authorization", "value": "Bearer " + self.token}]}

    async def close(self):
        if self.server:
            self.server.close()
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.server:
            await self.server.wait_closed()

    async def _forward(self, raw, downstream):
        reader, writer = await asyncio.open_unix_connection(self.socket_path, limit=LIMIT)
        try:
            writer.write(raw + b"\n")
            await writer.drain()
            result = asyncio.create_task(reader.readline())
            closed = asyncio.create_task(downstream.read(1))
            try:
                done, _ = await asyncio.wait((result, closed), return_when=asyncio.FIRST_COMPLETED)
                if closed in done:
                    raise ConnectionError("MCP caller disconnected")
                return json.loads(await result)
            finally:
                result.cancel()
                closed.cancel()
                await asyncio.gather(result, closed, return_exceptions=True)
        finally:
            writer.close()
            await writer.wait_closed()

    async def _http(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            async with asyncio.timeout(600):
                header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
                lines = header.decode("ascii").split("\r\n")
                method, path, _ = lines[0].split(" ")
                pairs = [line.split(":", 1) for line in lines[1:] if line]
                headers = {key.lower(): value.strip() for key, value in pairs}
                status, result = 200, None
                if not secrets.compare_digest(headers.get("authorization", ""), "Bearer " + self.token):
                    status = 401
                elif path != "/mcp":
                    status = 404
                elif method != "POST":
                    status = 405
                elif "transfer-encoding" in headers or sum(k.lower() == "content-length" for k, _ in pairs) != 1:
                    status = 400
                else:
                    length = int(headers.get("content-length", "0"))
                    if not 0 < length <= LIMIT:
                        status = 413
                    else:
                        raw = await reader.readexactly(length)
                        row = json.loads(raw)
                        if not isinstance(row, dict) or row.get("jsonrpc") != "2.0":
                            status = 400
                        elif "id" in row and row.get("method") in FORWARDED:
                            result = await self._forward(raw, reader)
                        else:
                            result = handle(self.socket_path, raw)
                            if result is None:
                                status = 202
                data = json.dumps(result, ensure_ascii=False).encode() if result is not None else b""
                writer.write((f"HTTP/1.1 {status} Result\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n").encode() + data)
                await writer.drain()
        except (ValueError, OSError, TimeoutError, UnicodeError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            self.tasks.discard(task)
