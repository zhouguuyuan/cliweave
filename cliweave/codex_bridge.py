"""Codex app-server model bridge with dynamic tools; Codex owns authentication and provider requests."""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import replace

from jsonschema import SchemaError, ValidationError, validate
from referencing import Registry
from referencing.exceptions import Unresolvable

from .bridge import RELAY_PREAMBLE, TOOL_PREFIX, _error, request_option_error
from .codex_session import prepare_codex_session
from .rpc_bridge import RPCBridgeSession


class CodexBridgeSession(RPCBridgeSession):
    def _configure_tools(self, body):
        # 全量工具按名称稳定编号；强制选择单个工具时保留调用方原有 tN。
        if body.get("tools") and body.get("tool_choice", {}).get("type", "auto") in {"auto", "any"}:
            body = {**body, "tools": sorted(body["tools"], key=lambda tool: tool["name"])}
        super()._configure_tools(body)

    def _take_usage(self):
        # 原生线程跨多个工具请求；只结算上次出站后新增的用量。
        if hasattr(self, "_current_total"):
            self._reported_total = self._current_total
        usage, self.usage = self.usage, None
        return usage

    async def start(self, body):
        if error := request_option_error(body, "codex"):
            return _error("unsupported_request_option", error)
        try:
            prompt = self.setup(body)
            prepare = self.host_connection.prepare_session if self.host_connection else prepare_codex_session
            session = prepare("codex-official", self._tmp.name, self.target.model)
            account = self.execution_account
            if account:
                session = replace(session, environment={**session.environment, **account.environment})
            # Disable native business execution while keeping the relay's ephemeral cwd writable for the
            # Codex app-server itself. User file operations still go through caller-owned dynamic tools.
            restrictions = {
                "features.shell_tool": False, "features.unified_exec": False,
                "features.apply_patch_freeform": False, "features.stable_environment_tools": False,
                "sandbox_workspace_write.writable_roots": [], "sandbox_workspace_write.network_access": False,
                "sandbox_workspace_write.exclude_slash_tmp": True, "sandbox_workspace_write.exclude_tmpdir_env_var": True,
                "features.multi_agent": False,
                "features.multi_agent_v2": False, "features.js_repl": False,
                "features.code_mode": False, "features.web_search": False,
                "web_search": "disabled", "apps._default.enabled": False,
                "plugins._default.enabled": False,
            }
            session = replace(session, overrides=session.overrides + tuple(f"{k}={json.dumps(v)}" for k, v in restrictions.items()))
            await self.launch(session.command("app-server", "--listen", "stdio://"), session.environment)
            await self.request("initialize", {"clientInfo": {"name": "cliweave", "version": "0.2.0"},
                                               "capabilities": {"experimentalApi": True}})
            await self.write_rpc({"method": "initialized", "params": {}})
            auth = await self.request("account/read", {"refreshToken": False})
            if (not isinstance(auth.get("account"), dict) or auth["account"].get("type") != "chatgpt"
                    or auth.get("requiresOpenaiAuth") is not True):
                return _error("official_login_required", "Codex did not confirm native ChatGPT authentication; inference not started")
            # Configured MCP services must not execute business tools implicitly. Disable each configured service while preserving managed denials.
            config = await self.request("config/read", {"includeLayers": False})
            servers = config.get("config", {}).get("mcp_servers", {})
            overrides = {f"mcp_servers.{name}.enabled": False for name in servers}
            tools = [{"type": "function", "name": name, "description": f'{tool["name"]}: ' + tool.get("description", ""),
                      "inputSchema": tool["input_schema"]} for name, tool in self._names.items()]
            instructions = RELAY_PREAMBLE + "Use only the declared dynamic tools. Tool mappings: " + self._tool_mapping()
            # An empty environment list suppresses native environment tools, including model-provided apply_patch.
            thread = await self.request("thread/start", {"model": self.target.model, "cwd": self._tmp.name, "environments": [],
                "ephemeral": True, "sandbox": "workspace-write", "approvalPolicy": "never", "config": overrides,
                "baseInstructions": instructions, "dynamicTools": tools})
            self.served_model = thread.get("model")
            self._thread = thread["thread"]["id"]
            turn = {"threadId": self._thread, "input": [{"type": "text", "text": prompt}]}
            effort = body.get("output_config", {}).get("effort")
            if effort:
                turn["effort"] = effort
            await self.request("turn/start", turn)
            return await self.prefetch()
        except (ValueError, TypeError, KeyError, OSError, TimeoutError):
            return _error("native_start_failed", "Cannot start the Codex model bridge; check native version, sign-in, and policy")

    async def native_event(self, row):
        method, params = row["method"], row.get("params", {})
        if "id" in row:
            if method == "item/tool/call":
                self._spawn(self._tool(row["id"], params))
            else:
                await self.write_rpc({"id": row["id"], "error": {"code": -32601, "message": "Native business tools are disabled"}})
                self.fail("permission_denied", "Codex requested native operations or permissions; denied without replay")
        elif method == "item/agentMessage/delta":
            text = params.get("delta")
            if isinstance(text, str) and text:
                self._visible = True
                self._queue.put_nowait({"type": "text", "text": text})
        elif method == "thread/tokenUsage/updated":
            counters = params.get("tokenUsage", {})
            usage = counters.get("last", {})
            cumulative = counters.get("total")
            if isinstance(cumulative, dict) and "inputTokens" in cumulative and "outputTokens" in cumulative:
                previous = getattr(self, "_reported_total", {})
                usage = {k: v - previous.get(k, 0) for k, v in cumulative.items()
                         if type(v) is int and v >= previous.get(k, 0)}
                self._current_total = {k: v for k, v in cumulative.items() if type(v) is int}
                if not any(usage.values()):
                    self.usage = None
                    return
            self.usage = {"input_tokens": usage.get("inputTokens"), "output_tokens": usage.get("outputTokens")}
            cached, total = usage.get("cachedInputTokens"), usage.get("inputTokens")
            if type(cached) is int and type(total) is int and 0 <= cached <= total:
                self.usage.update(input_tokens=total - cached, cache_read_input_tokens=cached)
            if type(usage.get("reasoningOutputTokens")) is int and usage["reasoningOutputTokens"] >= 0:
                self.usage["reasoning_tokens"] = usage["reasoningOutputTokens"]
        elif method == "model/rerouted":
            self.served_model = params.get("toModel")
        elif method == "item/started":
            if params.get("item", {}).get("type") not in {"userMessage", "agentMessage", "reasoning", "dynamicToolCall", "contextCompaction", "plan"}:
                self.fail("native_tool_forbidden", "Codex started an unauthorized native business tool; aborted")
        elif method == "error":
            if params.get("willRetry") is not True:
                self.fail("native_failed", "Codex returned a native model error")
        elif method == "turn/completed":
            turn = params.get("turn", {})
            if turn.get("status") != "completed" or turn.get("error") or self._waiters:
                self.fail("native_failed", "Codex turn did not satisfy the success contract")
            elif not self._failed:
                self._native_done = True
                self._queue.put_nowait({"type": "done", "status": "success", "usage": self._take_usage(), "stop_reason": "end_turn"})

    async def _tool(self, request_id, params):
        call_id = TOOL_PREFIX + uuid.uuid4().hex
        future = None
        try:
            tool = self._names.get(params.get("tool"))
            args = params.get("arguments")
            if self._failed or tool is None or not isinstance(args, dict):
                raise ValueError("Unknown dynamic tool")
            validate(args, tool["input_schema"], registry=Registry())
            future = asyncio.get_running_loop().create_future()
            self._waiters[call_id] = future
            self._visible = True
            self._queue.put_nowait({"type": "tool", "id": call_id, "name": tool["name"], "input": args,
                                    "usage": self._take_usage()})
            result = await future
            content = []
            for block in result["content"]:
                if block.get("type") != "text":
                    raise ValueError("Codex tool results currently support text only")
                content.append({"type": "inputText", "text": block["text"]})
            await self.write_rpc({"id": request_id, "result": {"contentItems": content, "success": not result.get("isError", False)}})
        except (ValueError, KeyError, TypeError, OSError, ValidationError, SchemaError, Unresolvable):
            self.fail("native_tool_failed", "Codex tool relay failed; no replay")
        finally:
            self._waiters.pop(call_id, None)
