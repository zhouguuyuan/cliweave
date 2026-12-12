"""原生 stdio RPC 回合的公共生命周期；不把任意 RPC 暴露到 HTTP。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import tempfile
from pathlib import Path

from .bridge import LIMIT, ClaudeBridgeSession, _error


def history_prompt(body):
    for message in body.get("messages", []):
        content = message.get("content", [])
        if isinstance(content, list) and any(b.get("type") not in {"text", "tool_use", "tool_result"} for b in content):
            raise ValueError("该原生桥只接受文本和客户端工具历史")
    return json.dumps({"system": body.get("system", []), "messages": body.get("messages", []),
                       "tool_choice": body.get("tool_choice", {"type": "auto"}),
                       "max_output_tokens_hint": body.get("max_tokens")}, ensure_ascii=False)


class RPCBridgeSession(ClaudeBridgeSession):
    def __init__(self, target, timeout=600, **host):
        super().__init__(target, timeout, **host)
        self.host_connection = host.get("connection")
        self._requests = {}
        self._sequence = 0
        self._native_done = False

    async def launch(self, command, environment):
        self.process = await asyncio.create_subprocess_exec(*command, cwd=self._tmp.name, env=environment,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True, limit=LIMIT)
        self._spawn(self._read_rpc())
        self._spawn(self._drain_stderr())

    def setup(self, body):
        prompt = history_prompt(body)
        self.tools = body.get("tools", [])
        self.choice = body.get("tool_choice", {"type": "auto"})
        self._names = {f"t{i}": self.tool_adapter(tool) for i, tool in enumerate(self.tools)
                       if self.choice["type"] != "none" and (self.choice["type"] != "tool" or tool["name"] == self.choice.get("name"))}
        self._tmp = tempfile.TemporaryDirectory(prefix="cliweave-rpc-")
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

    def fail(self, code="native_protocol_error", message="原生回合失败；不会重放"):
        if not self._failed:
            self._failed = True
            self._queue.put_nowait(_error(code, message))
            if self.process and self.process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGTERM)

    async def _read_rpc(self):
        try:
            while line := await self.process.stdout.readline():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise TypeError("无效 RPC 对象")
                if "method" in row:
                    await self.native_event(row)
                elif row.get("id") in self._requests:
                    future = self._requests[row["id"]]
                    if not future.done():
                        if "error" in row or not isinstance(row.get("result"), dict):
                            future.set_exception(ValueError("原生客户端拒绝请求"))
                        else:
                            future.set_result(row["result"])
            if not self._native_done:
                self.fail("native_output_closed", "原生连接在成功终态前关闭")
        except (ValueError, TypeError, KeyError, OSError):
            self.fail()
        finally:
            for future in self._requests.values():
                if not future.done():
                    future.set_exception(ValueError("原生连接已关闭"))

    async def wait_runner(self, timeout):
        # app-server/ACP 是常驻服务，协议成功后受控结束自有进程，不等待自然退出。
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
