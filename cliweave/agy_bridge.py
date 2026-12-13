"""agy ACP 模型桥：只批准无业务副作用的已注册 MCP 中继。"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path

from .bridge import LIMIT, _error, request_option_error
from .rpc_bridge import RPCBridgeSession


def agy_command(account=None, *, login=False):
    executable = shutil.which("agy")
    if not executable:
        raise ValueError("未找到 agy 原生客户端")
    arguments = [executable, "acp", "--stdio"]
    directory = account.directory if account else None
    if directory:
        arguments += ["--app-data-dir", directory]
    if login:
        arguments.append("--login")
    return arguments


def option_values(options):
    result = set()
    for option in options or []:
        if isinstance(option.get("value"), str):
            result.add(option["value"])
        result.update(option_values(option.get("options", [])))
    return result


class AgyBridgeSession(RPCBridgeSession):
    async def start(self, body):
        if error := request_option_error(body, "agy"):
            return _error("unsupported_request_option", error)
        try:
            prompt = self.setup(body)
            path = str(Path(self._tmp.name) / "relay.sock")
            self._server = await asyncio.start_unix_server(self._rpc, path, limit=LIMIT)
            await self.launch(agy_command(self.execution_account), dict(os.environ))
            init = await self.request("initialize", {"protocolVersion": 1, "clientInfo": {"name": "cliweave", "version": "0.2.0"},
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}})
            if init.get("protocolVersion") != 1 or "oauth-personal" not in {a.get("id") for a in init.get("authMethods", [])}:
                return _error("auth_mode_unverified", "agy 未声明 personal OAuth；未启动推理")
            await self.request("authenticate", {"methodId": "oauth-personal"})
            servers = []
            if self._names:
                if init.get("agentCapabilities", {}).get("mcpCapabilities", {}).get("http") is True:
                    from .http_relay import HTTPRelay
                    self._http_relay = HTTPRelay(path)
                    servers = [await self._http_relay.start()]
                else:
                    servers = [{"name": "cliweave", "command": sys.executable,
                                "args": ["-I", self.relay_script(), path], "env": []}]
            session = await self.request("session/new", {"cwd": self._tmp.name, "mcpServers": servers})
            self._session = session["sessionId"]
            await self.select_model(session)
            self._spawn(self._prompt(prompt))
            return await self.prefetch()
        except (ValueError, TypeError, KeyError, OSError, TimeoutError):
            return _error("native_start_failed", "agy ACP 桥无法启动；检查原生登录、模型声明、MCP 支持及策略")

    async def _close_impl(self):
        relay = getattr(self, "_http_relay", None)
        if relay:
            await relay.close()
        await super()._close_impl()

    async def select_model(self, session):
        options = session.get("configOptions", [])
        model_option = next((o for o in options if o.get("category") == "model"), None)
        model = self.target.model
        if model_option and model in option_values(model_option.get("options")):
            ack = await self.request("session/set_config_option", {"sessionId": self._session, "configId": model_option["id"], "value": model})
            actual = next((o.get("currentValue") for o in ack.get("configOptions", []) if o.get("id") == model_option["id"]), None)
            if actual != model:
                raise ValueError("原生客户端未确认模型配置")
            # 配置回执不是实际服务模型，不把它冒充 served_model。
            return
        models = session.get("models", {}).get("availableModels", [])
        if model in {m.get("modelId") for m in models}:
            base, _, level = model.rpartition("-")
            thought = next((o for o in options if o.get("category") == "thought_level"), None)
            if (model_option and thought and base in option_values(model_option.get("options"))
                    and level in option_values(thought.get("options"))):
                await self.request("session/set_config_option", {"sessionId": self._session, "configId": model_option["id"], "value": base})
                ack = await self.request("session/set_config_option", {"sessionId": self._session, "configId": thought["id"], "value": level})
                actual = {o.get("id"): o.get("currentValue") for o in ack.get("configOptions", [])}
                if actual.get(model_option["id"]) != base or actual.get(thought["id"]) != level:
                    raise ValueError("原生客户端未确认复合模型和思考级别")
            else:
                await self.request("session/set_model", {"sessionId": self._session, "modelId": model})
            return
        raise ValueError("原生客户端未声明该模型；请使用 agy models 查询原生模型名")

    async def _prompt(self, prompt):
        try:
            instructions = ("你是调用方的模型后端，以下 JSON 为完整有序历史。仅通过 cliweave MCP 工具提出操作，"
                            "真实操作由调用方审批执行。不要使用原生文件、终端、网络或代理工具。\n")
            result = await self.request("session/prompt", {"sessionId": self._session,
                "prompt": [{"type": "text", "text": instructions + prompt}]}, timeout=self.spec.timeout)
            if result.get("stopReason") != "end_turn" or self._waiters or self._failed:
                self.fail("native_failed", "agy 回合未满足 end_turn 成功契约")
                return
            buffered = getattr(self, "_warning_prefix", "")
            if buffered:
                self._queue.put_nowait({"type": "text", "text": buffered})
                self._warning_prefix = None
            self._native_done = True
            self._queue.put_nowait({"type": "done", "status": "success", "usage": self.usage, "stop_reason": "end_turn"})
        except (ValueError, OSError, TimeoutError):
            self.fail("native_failed", "agy 原生回合失败；不会重放")

    async def native_event(self, row):
        method, params = row["method"], row.get("params", {})
        if "id" in row:
            if method == "session/request_permission":
                call = params.get("toolCall", {})
                name = call.get("name")
                registered = name in {"mcp_cliweave_" + k for k in self._names}
                raw = call.get("rawInput")
                if name == "call_mcp_tool" and isinstance(raw, dict):
                    registered = (set(raw) == {"ServerName", "ToolName", "Arguments"} and raw.get("ServerName") == "cliweave"
                                  and raw.get("ToolName") in self._names and isinstance(raw.get("Arguments"), dict))
                option = next((o for o in params.get("options", []) if o.get("kind") == "allow_once"), None)
                if registered and option and params.get("sessionId") == self._session:
                    await self.write_rpc({"jsonrpc": "2.0", "id": row["id"], "result": {
                        "outcome": {"outcome": "selected", "optionId": option["optionId"]}}})
                else:
                    await self.write_rpc({"jsonrpc": "2.0", "id": row["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                    self.fail("permission_denied", "agy 请求非中继原生权限；已拒绝，不会重放")
            else:
                await self.write_rpc({"jsonrpc": "2.0", "id": row["id"], "error": {"code": -32601, "message": "Native business tools are disabled"}})
                self.fail("native_tool_forbidden", "agy 请求原生文件或终端操作；已拒绝")
        elif method == "session/update":
            if params.get("sessionId") != getattr(self, "_session", None):
                self.fail()
                return
            update = params.get("update", {})
            if update.get("sessionUpdate") == "agent_message_chunk" and update.get("content", {}).get("type") == "text":
                text = update["content"].get("text")
                if isinstance(text, str) and text and not self._failed:
                    prefix = getattr(self, "_warning_prefix", "")
                    if prefix is not None:
                        text = prefix + text
                        stripped = text.lstrip()
                        if stripped.startswith("⚠") or not stripped:
                            if "Individual quota reached." in text:
                                # agy 1.5.30 会把额度诊断作为普通文本 + end_turn 返回。
                                # 不把它当模型成功；不是结构化 429，也不授权自动换账号。
                                self.fail("native_quota_rejected", "agy 明确提示原生额度已达上限；不计推理成功，不自动重放")
                                return
                            if len(text) < 512:
                                self._warning_prefix = text
                                return
                        self._warning_prefix = None
                    self._visible = True
                    self._queue.put_nowait({"type": "text", "text": text})
            elif update.get("sessionUpdate") == "usage_update":
                self.usage = {"input_tokens": update.get("inputTokens"), "output_tokens": update.get("outputTokens")}
