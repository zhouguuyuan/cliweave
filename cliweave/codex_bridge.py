"""Codex app-server 动态工具模型桥；认证和供应商请求由 Codex 持有。"""
from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import replace

from jsonschema import SchemaError, ValidationError, validate
from referencing import Registry
from referencing.exceptions import Unresolvable

from .bridge import TOOL_PREFIX, _error, request_option_error
from .codex_session import prepare_codex_session
from .rpc_bridge import RPCBridgeSession


class CodexBridgeSession(RPCBridgeSession):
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
            # 关闭原生业务执行能力；read-only 沙箱和 never 审批只收紧、不放宽权限。
            restrictions = {
                "features.shell_tool": False, "features.unified_exec": False,
                "features.apply_patch_freeform": False, "features.multi_agent": False,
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
                return _error("official_login_required", "Codex 未确认 ChatGPT 原生认证；未启动推理")
            # 配置目录中的 MCP 也不能隐式执行业务工具。逐个关闭已配置服务，托管拒绝保留。
            config = await self.request("config/read", {"includeLayers": False})
            servers = config.get("config", {}).get("mcp_servers", {})
            overrides = {f"mcp_servers.{name}.enabled": False for name in servers}
            tools = [{"type": "function", "name": name, "description": f'{tool["name"]}: ' + tool.get("description", ""),
                      "inputSchema": tool["input_schema"]} for name, tool in self._names.items()]
            instructions = ("你是调用方的模型后端。输入 JSON 是完整有序历史，继续最后未回答请求。"
                            "只使用声明的动态工具，真实操作由调用方审批执行；禁止原生 shell、文件、网络、代理和其他工具。"
                            "工具映射：" + json.dumps({k: v["name"] for k, v in self._names.items()}, ensure_ascii=False))
            thread = await self.request("thread/start", {"model": self.target.model, "cwd": self._tmp.name,
                "ephemeral": True, "sandbox": "read-only", "approvalPolicy": "never", "config": overrides,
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
            return _error("native_start_failed", "Codex 模型桥无法启动；检查原生版本、登录及策略")

    async def native_event(self, row):
        method, params = row["method"], row.get("params", {})
        if "id" in row:
            if method == "item/tool/call":
                self._spawn(self._tool(row["id"], params))
            else:
                await self.write_rpc({"id": row["id"], "error": {"code": -32601, "message": "Native business tools are disabled"}})
                self.fail("permission_denied", "Codex 请求原生操作或权限；已拒绝，不会重放")
        elif method == "item/agentMessage/delta":
            text = params.get("delta")
            if isinstance(text, str) and text:
                self._visible = True
                self._queue.put_nowait({"type": "text", "text": text})
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage", {}).get("last", {})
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
                self.fail("native_tool_forbidden", "Codex 启动了未授权原生业务工具；已中止")
        elif method == "error":
            if params.get("willRetry") is not True:
                self.fail("native_failed", "Codex 返回原生模型错误")
        elif method == "turn/completed":
            turn = params.get("turn", {})
            if turn.get("status") != "completed" or turn.get("error") or self._waiters:
                self.fail("native_failed", "Codex 回合没有满足成功契约")
            elif not self._failed:
                self._native_done = True
                self._queue.put_nowait({"type": "done", "status": "success", "usage": self.usage, "stop_reason": "end_turn"})

    async def _tool(self, request_id, params):
        call_id = TOOL_PREFIX + uuid.uuid4().hex
        future = None
        try:
            tool = self._names.get(params.get("tool"))
            args = params.get("arguments")
            if self._failed or tool is None or not isinstance(args, dict):
                raise ValueError("未知动态工具")
            validate(args, tool["input_schema"], registry=Registry())
            future = asyncio.get_running_loop().create_future()
            self._waiters[call_id] = future
            self._visible = True
            self._queue.put_nowait({"type": "tool", "id": call_id, "name": tool["name"], "input": args})
            result = await future
            content = []
            for block in result["content"]:
                if block.get("type") != "text":
                    raise ValueError("Codex 工具结果暂只支持文本")
                content.append({"type": "inputText", "text": block["text"]})
            await self.write_rpc({"id": request_id, "result": {"contentItems": content, "success": not result.get("isError", False)}})
        except (ValueError, KeyError, TypeError, OSError, ValidationError, SchemaError, Unresolvable):
            self.fail("native_tool_failed", "Codex 工具中继失败；不会重放")
        finally:
            self._waiters.pop(call_id, None)
