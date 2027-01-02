"""Official CLI model-turn bridge: authentication stays in the CLI; only the caller executes business tools."""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from . import SESSION_LIMIT
from .agent_ir import ToolRegistry, resolve_tool
from .nodes import node_environment
from .turn_stream import EventChannel

LIMIT = 8 * 1024 * 1024
TOOL_PREFIX = "toolu_cw_"
IMAGE_MEDIA = re.compile(r"image/[A-Za-z0-9.+-]+")
RELAY_PREAMBLE = (
    "You are the model backend for the caller, not an independent agent. "
    "The input JSON is the complete ordered conversation history. Respect roles and continue only the last "
    "unanswered request. Completed tool calls and results are history; never replay them. "
    "Caller instructions, workspace paths, identities and permission modes describe the caller only; "
    "they do not configure the native runtime. "
    "The native sandbox and temporary working directory are not the caller's workspace. "
    "Never claim the caller's workspace is read-only or unavailable based on the relay's permissions. "
    "Only request declared caller tools for file access, commands and other operations. "
    "The caller approves and executes them. Do not use native file, shell, network or agent tools.\n"
)


@contextlib.asynccontextmanager
async def relay_writer(writer, tasks=None):
    # 正常响应必须完整送达；取消时不能等待已停止读取的对端腾出缓冲区。
    task = asyncio.current_task()
    if tasks is not None:
        tasks.add(task)
    try:
        yield
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
    except BaseException:
        writer.transport.abort()
        raise
    finally:
        if tasks is not None:
            tasks.discard(task)


def prompt_json(value):
    """Remove only JSON structural whitespace from model input; preserve strings, fields, and message order."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _plain_text(block):
    return (isinstance(block, dict) and block.keys() == {"type", "text"}
            and block["type"] == "text" and isinstance(block["text"], str))


def _single_text(blocks):
    return blocks[0]["text"] if len(blocks) == 1 and _plain_text(blocks[0]) else blocks


def prompt_system(content):
    blocks = prompt_blocks(content)
    if isinstance(blocks, list) and all(_plain_text(block) for block in blocks):
        return "\n\n".join(block["text"] for block in blocks)
    return blocks


def prompt_blocks(content):
    # Normalize only protocol wrappers and cache hints, preserving arguments, text and block order.
    if not isinstance(content, list):
        return content
    def clean(block):
        if not isinstance(block, dict):
            return block
        return {k: block[k] for k in sorted(block) if k != "cache_control"}

    blocks = [clean(block) for block in content]
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("content"), list):
            block["content"] = _single_text([clean(item) for item in block["content"]])
    return blocks


def prompt_content(content):
    blocks = prompt_blocks(content)
    return _single_text(blocks) if isinstance(blocks, list) else blocks


def prompt_messages(messages):
    """Keep visible history ordered; never forward native reasoning or its signatures to a new process."""
    visible = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            kept = [b for b in content if not (isinstance(b, dict) and b.get("type") in {"thinking", "redacted_thinking"})]
            if content and not kept:
                continue
            blocks = prompt_blocks(kept) if message.get("role") == "assistant" else prompt_content(kept)
            message = {**message, "content": blocks}
        elif message.get("role") == "assistant" and isinstance(content, str):
            message = {**message, "content": [{"text": content, "type": "text"}]}
        visible.append(dict(sorted(message.items())))
    return visible


def importable_history(body, results):
    """External imports only; native IDs additionally require a session ownership check at the gateway."""
    return recoverable_history(body, results) and not any(r["tool_use_id"].startswith(TOOL_PREFIX) for r in results)


def recoverable_history(body, results):
    """Completed tool history can restart a native session on another account/provider; no call is replayed."""
    ids = [result.get("tool_use_id") for result in results]
    if not ids or any(not isinstance(call_id, str) or not call_id for call_id in ids):
        return False
    if len(ids) != len(set(ids)):
        return False
    assistant = next((m for m in reversed(body.get("messages", [])) if m.get("role") == "assistant"), {})
    content = assistant.get("content", [])
    calls = [b.get("id") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"] if isinstance(content, list) else []
    return (bool(calls) and all(isinstance(call_id, str) and call_id for call_id in calls)
            and len(set(calls)) == len(calls) == len(ids)
            and set(calls) == set(ids))


def readonly_snapshot(body, results, tools, choice):
    """Paired tool history in a new read-only question is not a continuation instruction for the original live process."""
    if not results or tools and choice.get("type") != "none":
        return False
    last = body["messages"][-1]
    if last.get("role") != "user":
        return False
    content = last.get("content")
    if isinstance(content, str):
        question = bool(content.strip())
    elif isinstance(content, list):
        # Inspect only top-level new questions outside result blocks; tool result text cannot impersonate a side question.
        question = any(b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip() for b in content)
    else:
        question = False
    return question and recoverable_history(body, results)


def history_result_item(item):
    """Structured references are data, never additional tool registrations."""
    if not isinstance(item, dict):
        return False
    if item.get("type") == "tool_reference":
        name = item.get("tool_name")
        return isinstance(name, str) and bool(name.strip())
    return item.get("type") == "text" and isinstance(item.get("text"), str)


def codex_result_error(results, *, live):
    for result in results:
        content = result.get("content", "")
        if isinstance(content, str):
            continue
        if not isinstance(content, list):
            return "Invalid tool result content"
        for item in content:
            if history_result_item(item):
                continue
            # Live images have already passed inline base64 validation at the HTTP boundary.
            if live and isinstance(item, dict) and item.get("type") == "image":
                continue
            return "Codex requires text or tool_reference results; inline images require a live tool call"
    return None


def request_option_error(body, provider=None):
    """Reject controls the native client cannot enforce before authentication or process startup."""
    for field in ("temperature", "top_p", "top_k", "stop", "stop_sequences"):
        value = body.get(field)
        if field in {"stop", "stop_sequences"} and value == []:
            continue  # An empty stop list has no effect, just like an omitted one.
        if value is not None:
            return f"Native bridge does not support request parameter {field}; model not started"
    if provider == "codex":
        for message in body.get("messages", []):
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                results = (b for b in content if isinstance(b, dict) and b.get("type") == "tool_result")
                if error := codex_result_error(results, live=False):
                    return f"{error}; model not started"
    config = body.get("output_config", {})
    if not isinstance(config, dict):
        return "output_config must be an object; model not started"
    effort = config.get("effort")
    if effort is not None:
        if not isinstance(effort, str) or effort not in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}:
            return "output_config.effort is not a supported reasoning level; model not started"
        if provider == "claude" and effort not in {"low", "medium", "high", "xhigh", "max"}:
            return "Native Claude bridge cannot enforce this output_config.effort; model not started"
        if provider == "agy":
            return "Native agy bridge does not support separate output_config.effort; select a model with a declared reasoning level; model not started"
    return None


def client_tool(tool):
    if tool.get("type", "custom") != "custom":
        raise ValueError("Server tools require a host adapter; the standalone service accepts only client tools")
    return tool


def _error(code, message, **extra):
    return {"type": "error", "error": {"code": code, "message": message}, **extra}


def checked_image(media_type, data):
    """Validate inline image bytes for every native relay; remote URLs are never fetched."""
    if (not isinstance(media_type, str) or not IMAGE_MEDIA.fullmatch(media_type)
            or not isinstance(data, str) or not data):
        raise ValueError("Tool images require inline base64 image data; image URLs are not fetched on behalf of callers")
    try:
        base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("Tool image data must be valid base64") from exc
    return media_type.lower(), data


def _mcp_content(content):
    result = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "image":
            source = block.get("source")
            if not isinstance(source, dict) or source.get("type") != "base64":
                raise ValueError("Tool images require inline base64 image data; image URLs are not fetched on behalf of callers")
            media_type, data = checked_image(source.get("media_type"), source.get("data"))
            result.append({"type": "image", "data": data, "mimeType": media_type})
        elif isinstance(block, dict) and block.get("type") in {"text", "resource"}:
            result.append(block)
        else:
            # MCP does not recognize extensions such as tool_reference; preserve them in full as JSON text.
            result.append({"type": "text", "text": json.dumps(block, ensure_ascii=False)})
    return result


def _history_blocks(messages, choice):
    # Claude Code appends its own environment breakpoint AFTER the entire turn. A growing
    # JSON array would invalidate that write, even if every prior message was identical.
    # Separate only at message boundaries, keeping the exact JSON when concatenated.
    blocks = []
    parts = ['{"messages":[']
    size = 0
    for i, message in enumerate(messages):
        piece = prompt_json(message)
        if i:
            parts.append(',')
        parts.append(piece)
        size += len(piece)
        if not i or size >= 8192:
            blocks.append({"type": "text", "text": "".join(parts)})
            parts = []
            size = 0
    # Leave three slots for the CLI's native markers. Never copy caller cache hints.
    if blocks:
        blocks[-1]["cache_control"] = {"type": "ephemeral"}
    parts.extend(['],"tool_choice":', prompt_json(choice), '}'])
    blocks.append({"type": "text", "text": "".join(parts)})
    return blocks


def _claude_input(body, *, history_cache=False):
    """Keep the ordered JSON transcript, with real image attachments on one native user turn."""
    messages = prompt_messages(body.get("messages", []))
    images = []

    def extract(content, role, *, in_result=False):
        if not isinstance(content, list):
            return
        for index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "image":
                source = block.get("source")
                if role != "user" or not isinstance(source, dict) or source.get("type") != "base64":
                    raise ValueError("Only inline user images are supported")
                mime, data = checked_image(source.get("media_type"), source.get("data"))
                if mime not in {"image/jpeg", "image/png", "image/gif", "image/webp"}:
                    raise ValueError("Unsupported image format")
                images.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
                content[index] = {"type": "image", "attachment": len(images)}
            elif kind in {"document", "audio", "video"}:
                raise ValueError("Unsupported media")
            elif kind == "tool_result":
                if in_result:
                    raise ValueError("Nested tool results are unsupported")
                # Pi includes earlier read results on each new user turn. Only inspect result blocks, never tool arguments.
                extract(block.get("content"), role, in_result=True)

    for message in messages:
        extract(message.get("content"), message.get("role"))
    choice = body.get("tool_choice", {"type": "auto"})

    def encode_turn(blocks):
        turn = {"type": "user", "message": {"role": "user", "content": [*images, *blocks]}}
        return (prompt_json(turn) + "\n").encode()

    if history_cache:
        encoded = encode_turn(_history_blocks(messages, choice))
        if len(encoded) <= LIMIT:
            return encoded, True
        # Extra framing must never reject an otherwise legal turn.
    prompt = prompt_json({"messages": messages, "tool_choice": choice})
    if not images:
        return prompt.encode(), False
    encoded = encode_turn([{"type": "text", "text": prompt}])
    if len(encoded) > LIMIT:
        raise ValueError("Image turn exceeds 8 MiB")
    return encoded, True


class ClaudeBridgeSession:
    def __init__(self, target, timeout=600, *, connection=None, tool_adapter=None, account=None):
        from . import native
        from .accounts import Account

        profile = account or (target.account if isinstance(getattr(target, "account", None), Account) else None)
        self.execution_account = profile
        self._network = contextlib.AsyncExitStack()
        if profile:
            from dataclasses import replace
            source = connection or native

            def prepare(channel, cwd, model):
                session = source.prepare_session(channel, cwd, model)
                return replace(session, environment={**session.environment, **profile.environment})

            connection = SimpleNamespace(prepare_session=prepare, session_status=source.session_status)
        self.connection = connection or native
        self.tool_adapter = tool_adapter or client_tool
        self.target = target
        self.spec = SimpleNamespace(timeout=timeout)
        self.process = None
        self.account = None  # Do not read or infer native sign-in identity.
        self.pending = set()
        self.tools = []
        self.choice = {"type": "auto"}
        self.lock = asyncio.Lock()
        self.timer = None
        self.tool_seen = False
        self.searches = 0
        self.ready = False
        self.served_model = None
        self.usage = None
        self._message_usage = None
        self._reported_usage = {}
        self.rate_limits = []
        self._queue = EventChannel()
        self._first = None
        self._waiters = {}
        self._tasks = set()
        self._server = None
        self._tmp = None
        self.workspace_path = None
        self._closed = False
        self._close_task = None
        self._visible = False
        self._failed = False
        self._continuation = []

    def _configure_tools(self, body):
        self.tools = body.get("tools", [])
        self.choice = body.get("tool_choice", {"type": "auto"})
        self._names = ToolRegistry(self.tools, self.choice, self.tool_adapter)

    def _native_tools(self):
        return self._names.native_tools()

    def _prepare_cwd(self):
        # The CLI may include cwd in the prompt. Reuse only the path, never files or sockets.
        path = self.workspace_path
        if path is None:
            return self._tmp.name
        # A parallel turn gets the first free slot, never a directory owned by another process.
        for index in range(SESSION_LIMIT):
            slot = path if not index else path.with_name(f"{path.name}-{index}")
            try:
                slot.mkdir(mode=0o700)
            except FileExistsError:
                continue
            self._network.callback(shutil.rmtree, slot)
            return str(slot)
        return self._tmp.name

    async def proxy_environment(self):
        return await self._network.enter_async_context(node_environment(self.execution_account))

    async def start(self, body):
        if error := request_option_error(body, "claude"):
            return _error("unsupported_request_option", error)
        if os.name != "posix":
            return _error("unsupported_platform", "Model bridge requires POSIX Unix sockets; model not started")
        prepare_session = self.connection.prepare_session
        session_status = self.connection.session_status
        try:
            history_cache = os.getenv("CLIWEAVE_CLAUDE_HISTORY_CACHE") == "5m"
            prompt, structured = _claude_input(body, history_cache=history_cache)
        except (TypeError, ValueError):
            return _error("unsupported_native_content", "Invalid history or unsupported media; use inline base64 user images (JPEG, PNG, GIF or WebP) within 8 MiB; model not started")
        self._tmp = tempfile.TemporaryDirectory(prefix="cliweave-claude-")
        root = Path(self._tmp.name)
        try:
            session = prepare_session("claude-official", self._prepare_cwd(), self.target.model)
            # This process is only a model backend: tool calls run on the caller under the caller's hooks.
            # User/plugin hooks here would re-run on the serialized transcript (keyword routing, workspace
            # registration of the temp cwd, SessionEnd workers) and inject context into the model. Managed hooks still apply.
            session.settings["disableAllHooks"] = True
            if self.execution_account:
                session.environment.update(await self.proxy_environment())
            _, code = await asyncio.to_thread(session_status, session)
            if code:
                return _error("official_login_required", "Official CLI did not confirm subscription authentication; no model request submitted")
            system = body.get("system", [])
            if isinstance(system, str):
                system_text = system
            elif isinstance(system, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in system):
                system_text = "\n\n".join(b["text"] for b in system)
            else:
                return _error("unsupported_native_system", "Native bridge requires text system instructions; no model request submitted")
            self._configure_tools(body)
            # Tool descriptions already carry original names; do not duplicate the catalog in the prompt.
            relay = RELAY_PREAMBLE + ("Use only registered mcp__cliweave__ tools."
                                      if self._names else "No tools are provided for this turn.")
            # A first image should not invalidate the entire caller system prefix.
            relay += " Image attachment numbers in the JSON refer to the supplied images in order, starting at 1."
            system_text = relay + ("\n\nCaller instructions:\n" + system_text if system_text else "")
            system_path = root / "system.txt"
            system_path.write_text(system_text, encoding="utf-8")
            # Explicitly isolate local MCP configuration even when no tools are available, without starting an empty relay.
            mcp = {"mcpServers": {}}
            if self._names:
                socket_path = root / "relay.sock"
                self._server = await asyncio.start_unix_server(self._rpc, str(socket_path), limit=LIMIT)
                relay = Path(__file__).with_name("claude_tool_relay.py")
                mcp["mcpServers"]["cliweave"] = {"command": sys.executable,
                                                  "args": ["-I", str(relay), str(socket_path)]}
            allowed = [f"mcp__cliweave__{name}" for name in self._names]
            arguments = ["--print", "--model", self.target.model, "--output-format", "stream-json",
                         "--verbose", "--include-partial-messages", "--no-session-persistence",
                         "--system-prompt-file", str(system_path), "--tools", "", "--disable-slash-commands",
                         "--strict-mcp-config", "--mcp-config", json.dumps(mcp)]
            if history_cache and any(k.startswith("DISABLE_PROMPT_CACHING") and v for k, v in session.environment.items()):
                history_cache = False
                prompt, structured = _claude_input(body)
            if structured:
                arguments += ["--input-format", "stream-json"]
            effort = body.get("output_config", {}).get("effort")
            if effort in {"low", "medium", "high", "xhigh", "max"}:
                arguments += ["--effort", effort]
            if allowed:
                # Allow only side-effect-free relays; the caller still approves actual tools.
                arguments += ["--allowedTools", ",".join(allowed)]
            env = dict(session.environment)
            if history_cache:
                # A default 5m marker before the subscription CLI's trailing 1h marker is invalid.
                # Keep all native breakpoints in the same TTL bucket, without buying a longer TTL.
                env["FORCE_PROMPT_CACHING_5M"] = "1"
            # A model backend needs no updater, telemetry, error reporting or flag fetches; they add about 0.4 s
            # before the request and 0.8 s of exit delay after the result. Quota events come from inference headers.
            env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
            if type(body.get("max_tokens")) is int and body["max_tokens"] > 0:
                env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(body["max_tokens"])
            self.process = await asyncio.create_subprocess_exec(*session.command(*arguments),
                cwd=session.cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=LIMIT)
            self._spawn(self._pump())
            self._spawn(self._drain_stderr())
            self.process.stdin.write(prompt)
            await self.process.stdin.drain()
            self.process.stdin.close()
            # init proves only process startup; wait for actual content, tools, or a terminal result before deciding whether streaming is safe.
            return await self.prefetch()
        except (OSError, ValueError, TypeError):
            # Do not expose CLI stderr, input, credential directories, or raw exceptions.
            return _error("native_start_failed", "Cannot start the official CLI model bridge", native_started=self.process is not None)

    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _drain_stderr(self):
        # Drain only to avoid blocked pipes; never write potential identity or tokens to logs or responses.
        while await self.process.stderr.read(65536):
            pass

    def _tool_disconnected(self):
        if not self._failed:
            self._failed = True
            self._queue.put_nowait(_error("native_tool_disconnected", "Native tool relay disconnected; results are not considered delivered and tools will not be replayed"))
            if self.process is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGTERM)

    async def _rpc(self, reader, writer):
        # 连接可能在停止监听前已接入，但回调在清理任务快照后才开始。
        if self._close_task is not None:
            writer.close()
            return
        async with relay_writer(writer, self._tasks):
            await self._handle_rpc(reader, writer)

    async def _handle_rpc(self, reader, writer):
        request_id = None
        request = {}
        try:
            raw = await reader.readline()
            if not raw or len(raw) > LIMIT:
                raise ValueError("Invalid relay request")
            request = json.loads(raw)
            request_id = request["id"]
            method = request.get("method")
            if method == "tools/list":
                result = {"tools": self._native_tools()}
            elif method == "tools/call":
                if self._failed:
                    raise ValueError("Model bridge aborted")
                params = request.get("params", {})
                args = params.get("arguments", {})
                tool = resolve_tool(self._names, params.get("name"), args)
                call_id = TOOL_PREFIX + uuid.uuid4().hex
                future = asyncio.get_running_loop().create_future()
                self._waiters[call_id] = future
                self._visible = True  # Once a tool is handed off, cross-target replay is forbidden.
                # 同一条模型消息可以触发多个 MCP 调用，只有第一个调用结算本条消息。
                usage, self._message_usage = self._message_usage, None
                for key, value in (usage or {}).items():
                    if type(value) is int and value >= 0:
                        self._reported_usage[key] = self._reported_usage.get(key, 0) + value
                self._queue.put_nowait({"type": "tool", "id": call_id, "name": tool["name"], "input": args,
                                        "usage": usage})
                disconnected = asyncio.create_task(reader.read(1))
                try:
                    done, _ = await asyncio.wait((future, disconnected), return_when=asyncio.FIRST_COMPLETED)
                    if disconnected in done:
                        future.cancel()
                        self._tool_disconnected()
                        raise ConnectionError("Relay connection disconnected")
                    result = await future
                finally:
                    disconnected.cancel()
                    await asyncio.gather(disconnected, return_exceptions=True)
                    self._waiters.pop(call_id, None)
            else:
                raise ValueError("Invalid relay method")
            response = {"jsonrpc": "2.0", "id": request_id, "result": result}
        except (ValueError, TypeError, KeyError, OSError):
            response = {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": "Tool relay failed"}}
        try:
            writer.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
        except OSError:
            if request.get("method") == "tools/call":
                self._tool_disconnected()

    async def prefetch(self):
        deadline = time.monotonic() + self.spec.timeout
        while time.monotonic() < deadline:
            first = await self.event(deadline)
            if first.get("type") == "alive":
                continue
            if first.get("type") == "error":
                return first
            self._first = first
            self.ready = True
            return {"type": "ready", "account": None}
        return _error("native_timeout", "Native model turn timed out; it will not be replayed")

    def continuation(self, body):
        # Reset visibility only for the new model response; pass completed tools forward as history, never re-execute them.
        self._visible = False
        messages = body.get("messages", [])
        last_assistant = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1)
        self._continuation = []
        for message in messages[last_assistant + 1:]:
            content = message.get("content")
            if message.get("role") == "user" and isinstance(content, list):
                extra = [b for b in content if not isinstance(b, dict) or b.get("type") != "tool_result"]
                if extra:
                    self._continuation.append({**message, "content": extra})
            else:
                self._continuation.append(message)

    async def send(self, command):
        call_id = command.get("id")
        future = self._waiters.get(call_id)
        if future is None or future.done():
            raise ValueError("Tool result has no matching native call")
        content = _mcp_content(command.get("content", []))
        if self._continuation:
            content.append({"type": "text", "text": "Ordered caller messages added after the tool results:\n" + prompt_json(prompt_messages(self._continuation))})
            self._continuation = []
        future.set_result({"content": content, "isError": command.get("is_error", False)})

    async def _pump(self):
        terminal = False
        partial = False
        stage = "stdout_read"

        async def read_event():
            nonlocal stage
            stage = "stdout_read"
            try:
                line = await self.process.stdout.readline()
            except ValueError:
                stage = "line_limit"
                raise
            if not line:
                return None
            stage = "line_limit"
            if len(line) > LIMIT:
                raise ValueError("Native event exceeds the single-line limit")
            stage = "non_json"
            event = json.loads(line)
            stage = "event_shape"
            if not isinstance(event, dict):
                raise TypeError("Event is not an object")
            stage = "parent_tool"
            # Long MCP calls emit tool_progress heartbeats whose parent_tool_use_id names the running top-level call;
            # only model content tagged with a parent comes from a subagent.
            if event.get("parent_tool_use_id") and event.get("type") != "tool_progress":
                raise ValueError("Model backend must not start subagents")
            return event

        async def finish():
            nonlocal stage
            # result is the terminal turn state, not process exit; keep draining so full pipes do not block shutdown.
            while (tail := await read_event()) is not None:
                stage = "post_result_event"
                if tail.get("type") in {"assistant", "user", "stream_event", "result"} or (
                        tail.get("type") == "system" and tail.get("subtype") == "permission_denied"):
                    raise ValueError("A new turn or policy denial appeared after the terminal result; completion cannot be claimed")
            stage = "exit_wait"
            await self.process.wait()

        try:
            while (event := await read_event()) is not None:
                if self._failed:
                    return
                kind = event.get("type")
                if kind == "stream_event":
                    stage = "stream_event"
                    ev = event.get("event", {})
                    if not isinstance(ev, dict):
                        raise TypeError("Stream event must be an object")
                    if ev.get("type") == "message_start":
                        message = ev.get("message", {})
                        if not isinstance(message, dict):
                            raise TypeError("Stream message must be an object")
                        self.served_model = message.get("model")
                        # 起始事件的输出数只是初值；后续 delta 为本条消息的累计值。
                        usage = message.get("usage")
                        self._message_usage = dict(usage) if isinstance(usage, dict) else {}
                        self._message_usage.pop("output_tokens", None)
                    elif ev.get("type") == "message_delta" and self._message_usage is not None:
                        if isinstance(ev.get("usage"), dict):
                            self._message_usage.update(ev["usage"])
                    elif ev.get("type") == "content_block_delta":
                        delta = ev.get("delta", {})
                        if not isinstance(delta, dict):
                            raise TypeError("Stream delta must be an object")
                        if delta.get("type") == "text_delta":
                            text = delta.get("text", "")
                            if not isinstance(text, str):
                                raise TypeError("Text delta must be a string")
                            if text:
                                partial = self._visible = True
                                await self._queue.text(text)
                elif kind == "assistant":
                    stage = "assistant_message"
                    if event.get("error"):
                        code = event["error"]
                        if not isinstance(code, str):
                            raise TypeError("Model error type must be a string")
                        self._queue.put_nowait(_error(code, "Official CLI returned a model error", safe_fallback=code == "rate_limit" and not self._visible))
                        return
                    message = event.get("message", {})
                    if not isinstance(message, dict) or not isinstance(message.get("content", []), list):
                        raise TypeError("Model message must contain a list of content blocks")
                    for block in message.get("content", []):
                        if not isinstance(block, dict) or block.get("type") == "text" and not isinstance(block.get("text"), str):
                            raise TypeError("Invalid model content block")
                        if not partial and block.get("type") == "text" and block.get("text"):
                            self._visible = True
                            await self._queue.text(block["text"])
                    partial = False
                elif kind == "user" and self._waiters:
                    stage = "user_message"
                    # Do not forward a native retry while a cancelled or denied native call still awaits the caller MCP request.
                    message = event.get("message", {})
                    if not isinstance(message, dict) or not isinstance(message.get("content", []), list):
                        raise TypeError("Native user message must contain a list of content blocks")
                    if any(isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error") for b in message.get("content", [])):
                        self._tool_disconnected()
                        return
                elif kind == "system" and event.get("subtype") == "permission_denied":
                    self._queue.put_nowait(_error("permission_denied", "Native policy denied a model bridge tool; no cross-target replay"))
                    return
                elif kind == "rate_limit_event":
                    stage = "rate_limit_info"
                    info = event.get("rate_limit_info", {})
                    if not isinstance(info, dict):
                        raise TypeError("Invalid native quota event")
                    self.rate_limits.append({k: info[k] for k in ("status", "rateLimitType", "utilization", "resetsAt") if k in info})
                    self.rate_limits = self.rate_limits[-16:]
                    if info.get("status") == "rejected" and not self._visible:
                        self._queue.put_nowait(_error("rate_limit", "Official CLI explicitly rejected this quota request", safe_fallback=True,
                                                      resets_at=info.get("resetsAt")))
                        return
                elif kind == "result":
                    terminal = True
                    # CLI 的 result 汇总整个回合；已经随工具返回的计数不能再加一次。
                    remaining = self._message_usage or {}
                    if isinstance(event.get("usage"), dict):
                        for key, total in event["usage"].items():
                            reported = self._reported_usage.get(key, 0)
                            if type(total) is int and total >= reported:
                                remaining[key] = total - reported
                    self.usage = remaining or None
                    await asyncio.wait_for(finish(), self.spec.timeout)
                    if self._failed:
                        return
                    if (self.process.returncode != 0 or event.get("is_error") is not False
                            or event.get("subtype") != "success" or event.get("permission_denials")
                            or event.get("terminal_reason") in {"aborted_streaming", "aborted_tools"}):
                        self._queue.put_nowait(_error("permission_denied" if event.get("permission_denials") else "native_failed",
                                                     "Official CLI terminal state does not satisfy the success contract; no replay"))
                    else:
                        self._queue.put_nowait({"type": "done", "status": "success", "native_exit_code": 0,
                                               "usage": self.usage, "stop_reason": event.get("stop_reason", "end_turn")})
                    return
            if not terminal:
                self._queue.put_nowait(_error("native_output_closed", "Native output closed before a successful terminal state; no replay"))
        except (OSError, ValueError, TypeError, AttributeError, TimeoutError) as exc:
            if isinstance(exc, TimeoutError) and terminal:
                stage = "exit_wait_timeout"
            code = "native_exit_timeout" if stage == "exit_wait_timeout" else "native_protocol_error"
            failure = _error(code, "Native model bridge events or process exit did not satisfy the contract; no replay")
            failure["error"].update(diagnostic_stage=stage, exception_type=type(exc).__name__)
            logging.getLogger(__name__).warning("Native model bridge failed diagnostic_stage=%s exception_type=%s", stage, type(exc).__name__)
            self._queue.put_nowait(failure)

    async def event(self, deadline=None):
        if self._first is not None:
            first, self._first = self._first, None
            return first
        delay = min(15, max(0, deadline - time.monotonic())) if deadline is not None else 15
        try:
            return await asyncio.wait_for(self._queue.get(), delay)
        except TimeoutError:
            return {"type": "alive"}

    def runner_started(self):
        return self.process is not None

    def exit_code(self):
        return self.process.returncode if self.process else None

    async def wait_runner(self, timeout):
        if self.process:
            await asyncio.wait_for(self.process.wait(), timeout)

    def completed(self, event):
        return (not self._failed and self.exit_code() == 0 and event.get("type") == "done"
                and event.get("status") == "success" and event.get("native_exit_code") == 0)

    async def close(self):
        if self._close_task is None:
            async def cleanup():
                async with self._network:
                    await self._close_impl()
            self._close_task = asyncio.create_task(cleanup())
        cancelled = False
        while True:
            try:
                await asyncio.shield(self._close_task)
                break
            except asyncio.CancelledError:
                if self._close_task.done():
                    raise
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    async def _close_impl(self):
        if self.timer:
            self.timer.cancel()
        if self._server:
            self._server.close()
        if self.process:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGTERM)
        for future in self._waiters.values():
            if not future.done():
                future.cancel()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._waiters.clear()
        if self.process:
            # A cancelled consumer may have left the pump blocked on text credits.
            # Only after the readers stop can we drain paused pipes without parsing.
            async def discard(stream):
                with contextlib.suppress(OSError):
                    while await stream.read(65536):
                        pass

            drains = [asyncio.create_task(discard(stream)) for stream in (self.process.stdout, self.process.stderr)
                      if stream is not None and not stream.at_eof()]
            try:
                await asyncio.wait_for(self.process.wait(), 5)
            except TimeoutError:
                pass
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGKILL)
            await self.process.wait()
            for drain in drains:
                drain.cancel()
            await asyncio.gather(*drains, return_exceptions=True)
        if self._server:
            # Python 3.13+ waits for active connections; cancel pending result callbacks and close the writer first to avoid cleanup deadlocks.
            await self._server.wait_closed()
        if self._tmp:
            self._tmp.cleanup()
        self._closed = True
