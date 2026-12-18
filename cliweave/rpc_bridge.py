"""Shared lifecycle for native stdio RPC turns; arbitrary RPC is not exposed over HTTP."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import tempfile
from pathlib import Path

from .bridge import LIMIT, ClaudeBridgeSession, _error, prompt_json, prompt_messages, prompt_system


def history_prompt(body):
    messages = prompt_messages(body.get("messages", []))
    for message in messages:
        content = message.get("content", [])
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") not in {"text", "tool_use", "tool_result"}:
                    raise ValueError("This native bridge accepts only text, thinking, and client tool history")
                if block.get("type") == "tool_result" and isinstance(block.get("content"), list) and any(
                        not isinstance(nested, dict) or nested.get("type") != "text" for nested in block["content"]):
                    raise ValueError("A fresh native process accepts only text in historical tool results")
    return prompt_json({"system": prompt_system(body.get("system", [])), "messages": messages,
                        "tool_choice": body.get("tool_choice", {"type": "auto"}),
                        "max_output_tokens_hint": body.get("max_tokens")})


class RPCBridgeSession(ClaudeBridgeSession):
    def __init__(self, target, timeout=600, **host):
        super().__init__(target, timeout, **host)
        self.host_connection = host.get("connection")
        self._requests = {}
        self._sequence = 0
        self._native_done = False

    async def launch(self, command, environment):
        environment = {**environment, **await self.proxy_environment()}
        self.process = await asyncio.create_subprocess_exec(*command, cwd=self.cwd, env=environment,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True, limit=LIMIT)
        self._spawn(self._read_rpc())
        self._spawn(self._drain_stderr())

    def setup(self, body):
        prompt = history_prompt(body)
        self._configure_tools(body)
        self._tmp = tempfile.TemporaryDirectory(prefix="cliweave-rpc-")
        self.cwd = self._prepare_cwd()
        return prompt

    async def write_rpc(self, row):
        self.process.stdin.write((json.dumps(row, ensure_ascii=False) + "\n").encode())
        await self.process.stdin.drain()

    async def request(self, method, params, timeout=30):
        self._sequence += 1
        key = self._sequence
        future = asyncio.get_running_loop().create_future()
        self._requests[key] = future
        try:
            await self.write_rpc({"jsonrpc": "2.0", "id": key, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout)
        finally:
            self._requests.pop(key, None)

    def fail(self, code="native_protocol_error", message="Native turn failed; no replay", *, safe_fallback=False):
        if not self._failed:
            self._failed = True
            event = _error(code, message)
            if safe_fallback:
                event["safe_fallback"] = True
            self._queue.put_nowait(event)
            if self.process and self.process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGTERM)

    async def _read_rpc(self):
        try:
            while line := await self.process.stdout.readline():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise TypeError("Invalid RPC object")
                if "method" in row:
                    await self.native_event(row)
                elif row.get("id") in self._requests:
                    future = self._requests[row["id"]]
                    if not future.done():
                        if "error" in row or not isinstance(row.get("result"), dict):
                            future.set_exception(ValueError("Native client rejected the request"))
                        else:
                            future.set_result(row["result"])
            if not self._native_done:
                self.fail("native_output_closed", "Native connection closed before a successful terminal state")
        except (ValueError, TypeError, KeyError, OSError):
            self.fail()
        finally:
            for future in self._requests.values():
                if not future.done():
                    future.set_exception(ValueError("Native connection closed"))

    async def wait_runner(self, timeout):
        # app-server/ACP are persistent services; after protocol success, terminate the owned process in a controlled manner without waiting for natural exit.
        if self._native_done and self.process and self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGTERM)
        await super().wait_runner(timeout)

    def completed(self, event):
        return (self._native_done and not self._failed and event.get("type") == "done"
                and event.get("status") == "success" and self.exit_code() in {0, -signal.SIGTERM})

    async def native_event(self, row):
        raise NotImplementedError

    def relay_script(self):
        return str(Path(__file__).with_name("claude_tool_relay.py"))
