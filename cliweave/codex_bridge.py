"""Codex app-server model bridge with dynamic tools; Codex owns authentication and provider requests."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import replace
from itertools import groupby

from .agent_ir import resolve_tool, wire_name
from .bridge import RELAY_PREAMBLE, TOOL_PREFIX, _error, checked_image, prompt_json, request_option_error
from .codex_session import prepare_codex_session
from .rpc_bridge import RPCBridgeSession
from .turn_cache import CodexTurnUsage

_SEARCH_HINT = ": Use cw_ToolSearch for details before calling."
_INDEX_HINT = ": cw_ToolSearch"
_INDEX_GUIDE = ("Use cw_ToolSearch for deferred names (prefix + suffix if grouped). In exec, check ALL_TOOLS "
                "for aliases and signatures before calling.\n")


def _mcp_prefix(name):
    match name.split("__", 2):
        case ["mcp", server, suffix] if server and suffix:
            return f"mcp__{server}__"
    return None


def _index_bytes(value):
    # The JSON index travels as a string inside an input_text block.
    return len(prompt_json(prompt_json(value)).encode())


def _indexed_names(names):
    # Names arrive sorted. Factor only the display index, never the registered aliases.
    for prefix, group in groupby(names, _mcp_prefix):
        if not prefix:
            yield from group
            continue
        batch = list(group)
        if len(batch) > 1:
            entry = {"prefix": prefix, "suffixes": [name[len(prefix):] for name in batch]}
            if _index_bytes([entry]) < _index_bytes(batch):
                yield entry
                continue
        yield from batch


def _references(content):
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_reference":
                name = block.get("tool_name")
                if isinstance(name, str):
                    yield name


def _reference_details(names, descriptions):
    # Keep the first occurrence order and never infer membership from unrequested tools.
    groups = {}
    for name in names:
        groups.setdefault(descriptions[name], []).append(name)
    for description, tools in groups.items():
        target = {"tool_name": tools[0]} if len(tools) == 1 else {"tool_names": tools}
        yield {"type": "text", "text": prompt_json({**target, "description": description})}


class CodexBridgeSession(RPCBridgeSession):
    prefixes = None
    codex_turn_usage = None
    _last_reference_batch = None

    def _dynamic_tools(self, messages):
        tools = [{"type": "function", **tool} for tool in self._native_tools()]
        self._deferred_descriptions = {}
        search = self._names.get(wire_name("ToolSearch"))
        if self.choice["type"] != "auto" or not search or search.get("defer_loading"):
            return tools
        query = search["input_schema"].get("properties", {}).get("query")
        if not isinstance(query, dict) or query.get("type") != "string":
            return tools
        # 导入历史时保留已发现工具的完整说明。原生端始终直接注册全部别名和参数约束。
        loaded = {name for message in messages if message["role"] == "user" and isinstance(message["content"], list)
                  for block in message["content"] if block.get("type") == "tool_result" and not block.get("is_error")
                  for name in _references(block.get("content"))}
        for spec in tools:
            original = self._names[spec["name"]]
            name = original["name"]
            if original.get("defer_loading") is not True or name in loaded:
                continue
            hint = name + _SEARCH_HINT
            if len(spec["description"]) > len(hint):
                self._deferred_descriptions[name] = original["description"]
                spec["description"] = hint
        return tools

    def _code_mode_index(self, tools):
        # Strict Code Mode defers the entire catalog. Keep every upfront declaration
        # (including ToolSearch and imported references) in caller input, not policy.
        names = self._deferred_descriptions
        if not names:
            return None
        upfront, deferred = [], []
        for tool in tools:
            name = self._names[tool["name"]]["name"]
            if name in names:
                deferred.append((tool, name))
            else:
                upfront.append(tool)
        # Direct models still see every schema. Pay for the index out of repeated hint bytes alone.
        budget = len(names) * (len(_SEARCH_HINT) - len(_INDEX_HINT))
        if sum(len(tool["description"]) for tool in upfront) >= budget:
            return None
        index = prompt_json({"tools": upfront, "deferred_tools": list(_indexed_names(names))})
        overhead = len(prompt_json({"type": "input_text", "text": index}).encode()) + len(prompt_json(_INDEX_GUIDE))
        if overhead >= budget:
            return None
        for tool, name in deferred:
            tool["description"] = name + _INDEX_HINT
        return index

    async def send(self, command):
        descriptions = getattr(self, "_deferred_descriptions", None)
        batch = None
        if descriptions and not command.get("is_error"):
            content = command.get("content", [])
            names = tuple(dict.fromkeys(name for name in _references(content) if name in descriptions))
            # A narrower lookup must re-expand: Codex can truncate earlier tool output.
            if (names and not self._continuation and len(names) == len(content)
                    and all(block.keys() == {"type", "tool_name"} for block in content)):
                batch = names
            if names and (batch is None or batch != self._last_reference_batch):
                command = {**command, "content": [*content, *_reference_details(names, descriptions)]}
        await super().send(command)
        self._last_reference_batch = batch

    def _fail_codex_error(self, error):
        info = error.get("codexErrorInfo") if isinstance(error, dict) else None
        kind = status = None
        if isinstance(info, dict) and info:
            kind = next(iter(info))
            detail = info.get(kind)
            if isinstance(detail, dict):
                status = detail.get("httpStatusCode")
        elif isinstance(info, str):
            kind = info
        message = error.get("message") if isinstance(error, dict) else None
        logging.getLogger(__name__).warning(
            "codex_native_error kind=%s http_status=%s message=%s",
            kind, status, str(message)[:200] if message is not None else "")
        if kind == "contextWindowExceeded":
            self.fail("context_length_exceeded", "Codex context window exceeded; compact history and retry")
        elif kind == "usageLimitExceeded":
            self.fail("rate_limit", "Codex usage limit reached; retry after quota reset", safe_fallback=True)
        elif kind == "unauthorized":
            self.fail("authentication_failed", "Codex authentication failed; inspect native login")
        elif kind == "badRequest":
            self.fail("invalid_request", "Codex rejected the request; no replay")
        elif status == 429:
            self.fail("rate_limit", "Codex upstream rate limited; retry shortly", safe_fallback=True)
        else:
            self.fail("native_failed", "Codex returned a native model error")

    def _take_usage(self):
        # Report only the increment since the last response on this thread.
        if hasattr(self, "_current_total"):
            self._reported_total = self._current_total
        usage, self.usage = self.usage, None
        return usage

    async def event(self, deadline=None):
        event = await super().event(deadline)
        # Codex 可能在收到工具结果后才发计数。只取已到达的增量，不延迟工具交付。
        if event["type"] == "tool" and event["usage"] is None and self.usage is not None and not self._failed:
            event["usage"] = self._take_usage()
        return event

    async def start(self, body):
        if error := request_option_error(body, "codex"):
            return _error("unsupported_request_option", error)
        try:
            # Use a native instruction slot instead of repeating policy in user history.
            system = body.get("system", "")
            if isinstance(system, list):
                system = "\n\n".join(block["text"] for block in system)
            prompt = self.setup({**body, "system": ""})
            prepare = self.host_connection.prepare_session if self.host_connection else prepare_codex_session
            session = prepare("codex-official", self.cwd, self.target.model)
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
                # Do not advertise host skills or native actions the caller cannot dispatch.
                "skills.include_instructions": False, "features.goals": False,
                "tools.experimental_request_user_input.enabled": False, "tools.update_plan.enabled": False,
                # Models whose metadata selects multi-agent v2 ignore the feature flags; only
                # agents.enabled=false overrides them and drops native sub-agent tools and prompts.
                "features.multi_agent": False, "agents.enabled": False, "features.sleep_tool": False,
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
            tools = self._dynamic_tools(body["messages"])
            index = self._code_mode_index(tools)
            instructions = RELAY_PREAMBLE
            if index:
                overrides["features.code_mode_only_strict_3p_tools"] = True
                instructions += _INDEX_GUIDE
            if getattr(self, "turn_owner", None):
                instructions += ("The first input contains the complete history. Later turns in this thread contain "
                                 "only new ordered messages. Continue from the existing conversation.\n")
            instructions += "Use only the declared dynamic tools."
            params = {"model": self.target.model, "cwd": self.cwd, "sandbox": "workspace-write",
                      "approvalPolicy": "never", "config": overrides, "baseInstructions": instructions}
            developer = {"developerInstructions": system} if system else {}
            if self.prefixes is None:
                thread = await self.request("thread/start", {**params, **developer, "environments": [],
                                                             "ephemeral": True, "dynamicTools": tools})
            else:
                try:
                    thread = await self.prefixes.fork(self, params, tools, developer, auth["account"], config["config"])
                except (ValueError, TypeError, KeyError, OSError, TimeoutError):
                    return _error("native_start_failed", "Cannot verify an empty Codex prefix or safe fork; check Codex version, "
                                  "template and policy, or omit --cache-prefix. Inference not started.")
            self.served_model = thread.get("model")
            self._thread = thread["thread"]["id"]
            return await self._start_turn(prompt, body, index=index)
        except (ValueError, TypeError, KeyError, OSError, TimeoutError):
            return _error("native_start_failed", "Cannot start the Codex model bridge; check native version, sign-in, and policy")

    async def _start_turn(self, prompt, body, *, index=None):
        turn = {"threadId": self._thread, "input": [{"type": "text", "text": prompt}]}
        if index:
            turn["input"].insert(0, {"type": "text", "text": index})
        if self.prefixes is not None:
            # thread/fork 没有 environments 参数，每轮都显式关闭本地环境工具。
            turn["environments"] = []
        effort = body.get("output_config", {}).get("effort")
        if effort:
            turn["effort"] = effort
        self._turn_id = None
        self.codex_turn_usage = CodexTurnUsage(self.codex_turn_usage, getattr(self, 'prefix_status', None),
                                               bool(self._deferred_descriptions))
        result = await self.request("turn/start", turn)
        self._turn_id = result.get("turn", {}).get("id")
        if getattr(self, "_resuming", False) and (
                not self._turn_id or self._turn_id == self._previous_turn
                or self._native_done and self._finished_turn != self._turn_id):
            raise ValueError("Native thread did not acknowledge a distinct matching turn")
        return await self.prefetch()

    def reusable(self):
        return (self._native_done and not self._failed and not self._closed and self.process is not None
                and self.process.returncode is None and not self.process.stdout.at_eof()
                and not self._waiters and self._queue.empty() and not self._requests
                and self._first is None and self._turn_id and self._finished_turn == self._turn_id
                and self.served_model == self.target.model)

    async def next_turn(self, body, tail):
        from .bridge import prompt_messages

        self._resuming = True
        self._previous_turn = self._turn_id
        self._native_done = self._visible = self.tool_seen = False
        self._finished_turn = None
        self.usage = None
        # Keep cumulative token baselines: the app-server reports totals for the entire thread.
        prompt = "Continue the same conversation. Only new ordered messages follow:\n" + prompt_json(
            {"messages": prompt_messages(tail), "tool_choice": self.choice, "max_output_tokens_hint": body["max_tokens"]})
        return await self._start_turn(prompt, body)

    async def native_event(self, row):
        method, params = row["method"], row.get("params", {})
        if getattr(self, "_resuming", False):
            turn_id = params.get("turn", {}).get("id") if method == "turn/completed" else params.get("turnId")
            if (params.get("threadId", self._thread) != self._thread
                    or turn_id is not None and (turn_id == self._previous_turn or self._turn_id and turn_id != self._turn_id)
                    or method == "turn/completed" and not turn_id):
                self.fail("native_protocol_error", "Mismatched native turn; no replay")
                return
        if method in {"turn/completed", "thread/compacted", "model/rerouted"} or (
                method in {"item/started", "item/completed"} and params.get("item", {}).get("type") == "contextCompaction"):
            self._last_reference_batch = None
        if "id" in row:
            if method == "item/tool/call":
                self._register_tool(row["id"], params)
            else:
                await self.write_rpc({"id": row["id"], "error": {"code": -32601, "message": "Native business tools are disabled"}})
                self.fail("permission_denied", "Codex requested native operations or permissions; denied without replay")
        elif method == "item/agentMessage/delta":
            text = params.get("delta")
            if isinstance(text, str) and text:
                self._visible = True
                await self._queue.text(text)
        elif method == "thread/tokenUsage/updated":
            counters = params.get("tokenUsage", {})
            usage = counters.get("last", {})
            cumulative = counters.get("total")
            if self.codex_turn_usage is not None:
                self.codex_turn_usage.observe(cumulative)
            if isinstance(cumulative, dict) and "inputTokens" in cumulative and "outputTokens" in cumulative:
                previous = getattr(self, "_reported_total", None)
                self._current_total = {k: v for k, v in cumulative.items() if type(v) is int and v >= 0}
                # Only a new thread starts at zero. Missing counters have no delta until the next baseline.
                usage = self._current_total if previous is None else {
                    k: v - previous[k] for k, v in self._current_total.items() if k in previous and v >= previous[k]}
                if not any(usage.values()):
                    self.usage = None
                    return
            self.usage = {"input_tokens": usage.get("inputTokens"), "output_tokens": usage.get("outputTokens")}
            cached, total = usage.get("cachedInputTokens"), usage.get("inputTokens")
            if type(cached) is int and type(total) is int and 0 <= cached <= total:
                self.usage.update(input_tokens=total - cached, cache_read_input_tokens=cached)
            if type(usage.get("reasoningOutputTokens")) is int and usage["reasoningOutputTokens"] >= 0:
                self.usage["reasoning_tokens"] = usage["reasoningOutputTokens"]
        elif method == "account/rateLimits/updated":
            limits = params.get('rateLimits') if isinstance(params, dict) else None
            if isinstance(limits, dict) and limits.get('limitId') == 'codex':
                from .quotas import codex_quota
                report = codex_quota({'rateLimits': limits})
                if report['windows']:
                    self.codex_limits = {'source': 'codex:account/rateLimits/updated',
                                         'checked_at': report['checked_at'], 'windows': report['windows']}
        elif method == "model/rerouted":
            self.served_model = params.get("toModel")
        elif method == "item/started":
            if params.get("item", {}).get("type") not in {"userMessage", "agentMessage", "reasoning", "dynamicToolCall", "contextCompaction", "plan"}:
                self.fail("native_tool_forbidden", "Codex started an unauthorized native business tool; aborted")
        elif method == "error":
            if params.get("willRetry") is not True:
                self._fail_codex_error(params.get("error"))
        elif method == "turn/completed":
            turn = params.get("turn", {})
            if turn.get("status") != "completed" or turn.get("error") or self._waiters:
                if isinstance(turn.get("error"), dict):
                    self._fail_codex_error(turn["error"])
                else:
                    self.fail("native_failed", "Codex turn did not satisfy the success contract")
            elif not self._failed:
                self._finished_turn = turn.get("id")
                self._native_done = True
                self._queue.put_nowait({"type": "done", "status": "success", "usage": self._take_usage(), "stop_reason": "end_turn"})

    def _register_tool(self, request_id, params):
        # Register in wire order: another buffered row can arrive before a task runs.
        if self._failed or self._native_done or not isinstance(params, dict):
            self.fail("native_tool_failed", "Invalid native tool request; no replay")
            return
        args = params.get("arguments")
        try:
            tool = resolve_tool(self._names, params.get("tool"), args)
        except (ValueError, KeyError, TypeError):
            self.fail("native_tool_failed", "Codex tool relay failed; no replay")
            return
        call_id = TOOL_PREFIX + uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._waiters[call_id] = future
        if self.codex_turn_usage is not None:
            self.codex_turn_usage.tool(tool['name'])
        self._visible = True
        self._queue.put_nowait({"type": "tool", "id": call_id, "name": tool["name"], "input": args,
                                "usage": self._take_usage()})
        self._spawn(self._reply_tool(request_id, call_id, future))

    async def _reply_tool(self, request_id, call_id, future):
        try:
            result = await future
            content = []
            for block in result["content"]:
                if block.get("type") == "text":
                    content.append({"type": "inputText", "text": block["text"]})
                elif block.get("type") == "image":
                    media_type, data = checked_image(block.get("mimeType"), block.get("data"))
                    content.append({"type": "inputImage", "imageUrl": f"data:{media_type};base64,{data}"})
                else:
                    raise ValueError("Codex dynamic tool results support text and inline images only")
            await self.write_rpc({"id": request_id, "result": {"contentItems": content, "success": not result.get("isError", False)}})
        except (ValueError, KeyError, TypeError, OSError):
            self.fail("native_tool_failed", "Codex tool relay failed; no replay")
        finally:
            self._waiters.pop(call_id, None)
