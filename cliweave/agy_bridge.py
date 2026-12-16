"""agy ACP model bridge: approve only registered MCP relays without business side effects."""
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
        raise ValueError("Native agy client not found")
    arguments = [executable, "acp", "--stdio"]
    directory = account.directory if account else None
    if directory:
        arguments += ["--app-data-dir", directory]
    if login:
        arguments.append("--login")
    return arguments


def option_values(options):
    # ACP select accepts flat or grouped lists; preserve native order and protocol values rather than display names.
    for option in options or []:
        if not isinstance(option, dict):
            raise ValueError("Invalid ACP configuration option")
        if isinstance(option.get("value"), str) and option["value"]:
            yield option["value"]
        elif isinstance(option.get("options"), list):
            yield from option_values(option["options"])
        else:
            raise ValueError("Missing ACP option value")


def model_option_for(session):
    return next((item for item in session.get("configOptions") or [] if item.get("category") == "model"), None)


def acp_models(session):
    option = model_option_for(session) or {}
    legacy = session.get("models") or {}
    # Legacy catalogs may declare additional composite models with reasoning levels; preserve these optional values.
    ids = dict.fromkeys(option_values(option.get("options")))
    current = option.get("currentValue")
    ids.update((row["modelId"], None) for row in legacy.get("availableModels", []))
    if current not in ids:
        current = legacy.get("currentModelId")
    return [{"id": name, "default": name == current} for name in ids]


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
                return _error("auth_mode_unverified", "agy did not declare personal OAuth; inference was not started")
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
            return _error("native_start_failed", "Cannot start the agy ACP bridge; check native sign-in, model declarations, MCP support, and policy")

    async def _close_impl(self):
        relay = getattr(self, "_http_relay", None)
        if relay:
            await relay.close()
        await super()._close_impl()

    async def select_model(self, session):
        options = session.get("configOptions") or []
        model_option = model_option_for(session)
        model = self.target.model
        if model_option and model in option_values(model_option.get("options")):
            ack = await self.request("session/set_config_option", {"sessionId": self._session, "configId": model_option["id"], "value": model})
            actual = next((o.get("currentValue") for o in ack.get("configOptions", []) if o.get("id") == model_option["id"]), None)
            if actual != model:
                raise ValueError("Native client did not confirm model configuration")
            # A configuration receipt is not an observed serving model; do not present it as served_model.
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
                    raise ValueError("Native client did not confirm the composite model and reasoning level")
            else:
                await self.request("session/set_model", {"sessionId": self._session, "modelId": model})
            return
        raise ValueError("Native client did not declare this model; use agy models to list native model names")

    async def _prompt(self, prompt):
        try:
            instructions = ("You are the model backend for the caller. The following JSON is the complete ordered history. Propose operations only through cliweave MCP tools."
                            "The caller approves and executes actual operations. Do not use native file, terminal, network, or agent tools.\n")
            result = await self.request("session/prompt", {"sessionId": self._session,
                "prompt": [{"type": "text", "text": instructions + prompt}]}, timeout=self.spec.timeout)
            if result.get("stopReason") != "end_turn" or self._waiters or self._failed:
                self.fail("native_failed", "agy turn did not satisfy the end_turn success contract")
                return
            buffered = getattr(self, "_warning_prefix", "")
            if buffered:
                self._queue.put_nowait({"type": "text", "text": buffered})
                self._warning_prefix = None
            self._native_done = True
            self._queue.put_nowait({"type": "done", "status": "success", "usage": self.usage, "stop_reason": "end_turn"})
        except (ValueError, OSError, TimeoutError):
            self.fail("native_failed", "Native agy turn failed; it will not be replayed")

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
                    self.fail("permission_denied", "agy requested non-relay native permissions; denied without replay")
            else:
                await self.write_rpc({"jsonrpc": "2.0", "id": row["id"], "error": {"code": -32601, "message": "Native business tools are disabled"}})
                self.fail("native_tool_forbidden", "agy requested native file or terminal operations; denied")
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
                                # agy 1.5.30 can return quota diagnostics as ordinary text plus end_turn.
                                # Do not count this as model success; it is not a structured 429 or permission to switch accounts automatically.
                                self.fail("native_quota_rejected", "agy explicitly reported a native quota limit; inference is not successful and will not be replayed automatically")
                                return
                            if len(text) < 512:
                                self._warning_prefix = text
                                return
                        self._warning_prefix = None
                    self._visible = True
                    self._queue.put_nowait({"type": "text", "text": text})
            elif update.get("sessionUpdate") == "usage_update":
                self.usage = {"input_tokens": update.get("inputTokens"), "output_tokens": update.get("outputTokens")}
