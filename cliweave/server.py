"""Local Messages upstream: official CLIs supply models; callers own tools and pool policy."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import tempfile
import time
import uuid
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from jsonschema import Draft202012Validator, SchemaError

from . import DEFAULT_MAX_SESSIONS, SESSION_LIMIT
from .accounts import PluginDenied, UnsupportedRouteOption
from .bridge import (
    LIMIT,
    ClaudeBridgeSession,
    prompt_content,
    recoverable_history,
    readonly_snapshot,
    request_option_error,
)
from .protocols import coalesce_messages
from .turn_cache import TurnPrefix


THREAD_REUSE_TTL = 600


def _thread_reuse_enabled(headers):
    """Use Claude Code's documented session identity as an implicit reuse opt-in."""
    explicit = headers.get("x-cliweave-thread-reuse")
    if explicit is not None:
        return explicit.strip() == "1"
    return bool(headers.get("x-claude-code-session-id", "").strip())


class RequestError(ValueError):
    def __init__(self, status, code, message):
        self.status, self.code = status, code
        super().__init__(message)


def _error(event):
    error = event.get("error", {})
    safe = event.get("safe_fallback") is True
    return RequestError(429 if safe else 400 if error.get("code") == "unsupported_request_option" else 502,
                        "rate_limit_error" if safe else error.get("code", "native_failed"),
                        error.get("message", "Native model did not complete; no replay"))


def _routing_session(headers, body, cache_key=None):
    # Routing hints never change tool-result or stored-history ownership.
    session = (headers.get("x-session-id") or headers.get("x-claude-code-session-id")
               or headers.get("session_id") or headers.get("session-id"))
    if session:
        return session
    user = body.get("metadata", {}).get("user_id")
    if user and user.lstrip().startswith("{"):
        try:
            session = json.loads(user).get("session_id")
            if isinstance(session, str) and session.strip():
                session.encode("utf-8")
                return session
        except (ValueError, RecursionError):
            pass
    if cache_key:
        return "cache:" + hashlib.sha256(cache_key.encode()).hexdigest()
    return None


def _catalog(tools):
    # Messages may omit the empty description and custom type that other wire formats make explicit.
    return sorted(({"type": "custom", "description": "", **{k: v for k, v in tool.items()
                   if k not in {"cache_control", "defer_loading"}}} for tool in tools), key=lambda tool: tool["name"])


# Only compare away volatile Claude Code fingerprints in a complete leading metadata line.
# Never rewrite the system text sent to the native process.
_CLIENT_HEADER = re.compile(
    r"\A(x-anthropic-billing-header: cc_version=[0-9]+\.[0-9]+\.[0-9]+\.)[0-9a-f]{3}"
    r"(; cc_entrypoint=cli;)(?: cch=[0-9a-f]{5};)?(?=\n|\Z)"
)


def _process_controls(body):
    system = body.get("system", "")
    text = system if isinstance(system, str) else "\n\n".join(block["text"] for block in system)
    inline = [(i, message.get("cliweave_original_role", "system"), prompt_content(message["content"]))
              for i, message in enumerate(body["messages"]) if message["role"] == "system"]
    comparable = _CLIENT_HEADER.sub(r"\g<1>000\2", text)
    return comparable, inline, body["max_tokens"], body.get("output_config", {}).get("effort")


def _control_fingerprint(control):
    system, inline, max_tokens, effort = control
    def digest(value):
        return hashlib.blake2b(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(), digest_size=6).hexdigest()
    return {"system": [len(system), digest(system)], "inline_count": len(inline), "inline": digest(inline),
            "max_tokens": max_tokens, "effort": effort}


def _log_control_change(previous, current):
    before, after = _control_fingerprint(previous), _control_fingerprint(current)
    fields = [key for key in before if before[key] != after[key]]
    logging.getLogger(__name__).warning("continuation_control_changed fields=%s before=%s after=%s", fields, before, after)


def _system_context_updates(previous, current, messages):
    """Forward mutable historical system/developer context that changed before the last assistant turn."""
    def key(role, content):
        return json.dumps([role, content], ensure_ascii=False, separators=(",", ":"), sort_keys=True)

    remaining = Counter(key(role, content) for _, role, content in previous[1])
    last = max((i for i, message in enumerate(messages) if message.get("role") == "assistant"), default=-1)
    updates = []
    for index, role, content in current[1]:
        value = key(role, content)
        if remaining[value]:
            remaining[value] -= 1
            continue
        if index <= last:
            updates.append({"role": "system", "content": [{
                "type": "text",
                "text": "Updated caller context:\n" + json.dumps(
                    {"role": role, "content": content}, ensure_ascii=False, separators=(",", ":")),
            }]})
    return updates


def _continuation_body(body, updates):
    if not updates:
        return body
    return {**body, "messages": [*body["messages"], *updates]}


def _check_schema(schema, validated):
    if validated is None:
        Draft202012Validator.check_schema(schema)
        return
    # Cache only this app’s schema-validation digest, never caller definitions or execution authority.
    key = hashlib.blake2b(json.dumps(schema, sort_keys=True, separators=(",", ":")).encode(), digest_size=32).digest()
    if key in validated:
        validated.move_to_end(key)
        return
    Draft202012Validator.check_schema(schema)
    validated[key] = None
    if len(validated) > 512:
        validated.popitem(last=False)


def _validate(body, validated=None):
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"]:
        raise ValueError("A non-empty model route name is required")
    if error := request_option_error(body):
        raise RequestError(400, "unsupported_request_option", error)
    if type(body.get("max_tokens")) is not int or body["max_tokens"] <= 0:
        raise ValueError("max_tokens must be a positive integer")
    if type(body.get("stream", False)) is not bool:
        raise ValueError("stream must be a boolean")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("Non-empty ordered messages are required")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"user", "assistant", "system"}:
            raise ValueError("Invalid message role")
        content = message.get("content")
        if not isinstance(content, (str, list)) or isinstance(content, list) and any(
                not isinstance(b, dict) or not isinstance(b.get("type"), str) for b in content):
            raise ValueError("Message content must be text or a list of content blocks")
        if isinstance(content, list) and any(b["type"] == "tool_result" and b.get("status") is not None for b in content):
            raise RequestError(400, "unsupported_async_tool_result", "Asynchronous tool state is unsupported; no results consumed or active session continued")
    system = body.get("system", [])
    if not isinstance(system, str) and not (isinstance(system, list) and all(
            isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) for b in system)):
        raise ValueError("system must contain text system instructions")
    tools = body.get("tools", [])
    if not isinstance(tools, list):
        raise TypeError("tools must be a list")
    names = set()
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"] or tool["name"] in names:
            raise ValueError("Tool names must be unique non-empty strings")
        if tool.get("type", "custom") != "custom":
            raise RequestError(400, "unsupported_server_tool", "The standalone service supports only client tools; server tools require host adaptation")
        if not isinstance(tool.get("input_schema"), dict):
            raise TypeError("Client tools require input_schema")
        _check_schema(tool["input_schema"], validated)
        names.add(tool["name"])
    config = body.get("output_config", {})
    if not isinstance(config, dict) or config.get("effort") is not None and not isinstance(config["effort"], str):
        raise ValueError("output_config.effort must be text")
    choice = body.get("tool_choice", {"type": "auto"})
    if not isinstance(choice, dict) or choice.get("type") not in {"auto", "none", "any", "tool"}:
        raise ValueError("tool_choice is invalid")
    if choice["type"] == "any" and not names:
        raise RequestError(400, "invalid_request_error", "tool_choice=any requires at least one tool; model not started")
    if choice["type"] == "tool" and choice.get("name") not in names:
        raise ValueError("tool_choice refers to an unknown tool")
    metadata = body.get("metadata", {})
    if not isinstance(metadata, dict) or metadata.get("user_id") is not None and not isinstance(metadata["user_id"], str):
        raise ValueError("metadata.user_id must be a string")
    messages = body["messages"] = coalesce_messages(messages)
    last = max((i for i, m in enumerate(messages) if m["role"] == "assistant"), default=-1)
    results = [b for m in messages[last + 1:] if m["role"] == "user" and isinstance(m["content"], list)
               for b in m["content"] if b["type"] == "tool_result"]
    ids = [b.get("tool_use_id") for b in results]
    if any(not isinstance(i, str) or not i for i in ids) or len(ids) != len(set(ids)):
        raise ValueError("Tool result IDs must be unique non-empty strings")
    for result in results:
        content = result.get("content", "")
        if not isinstance(content, (str, list)) or isinstance(content, list) and any(not isinstance(b, dict) for b in content):
            raise ValueError("Invalid tool result content")
        if type(result.get("is_error", False)) is not bool:
            raise ValueError("is_error must be a boolean")
    return tools, choice, results


def _usage(value):
    value = value if isinstance(value, dict) else {}
    result = {key: value[key] if type(value.get(key)) is int and value[key] >= 0 else 0
              for key in ("input_tokens", "output_tokens")}
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens", "reasoning_tokens"):
        if type(value.get(key)) is int and value[key] >= 0:
            result[key] = value[key]
    return result


def create_app(model="claude-opus-5-5", timeout=600, max_sessions=DEFAULT_MAX_SESSIONS, *, store=None, api_key=None, management_key=None):
    if not 1 <= timeout <= 3600 or type(max_sessions) is not int or not 1 <= max_sessions <= SESSION_LIMIT:
        raise ValueError(f"Timeout must be 1–3600 seconds and session limit 1–{SESSION_LIMIT}")
    if store is not None and (not api_key or not management_key or api_key == management_key):
        raise ValueError("Multi-account service requires distinct inference and management keys")
    sessions = {}
    validated = OrderedDict()
    idle = OrderedDict()

    def evict(owner):
        session = idle.pop(owner)
        session.timer.cancel()
        session.timer = None
        return session

    def retire(owner):
        asyncio.create_task(evict(owner).close())

    async def remove(key, session):
        if sessions.get(key, (None,))[0] is session:
            sessions.pop(key)
        await session.close()

    def expire(key, session):
        # Detach synchronously: a continuation must not acquire a session already scheduled for shutdown.
        if sessions.get(key, (None,))[0] is session:
            sessions.pop(key)
            asyncio.create_task(session.close())

    workspace_root = None
    workspace_key = secrets.token_bytes(16)

    @asynccontextmanager
    async def lifespan(app):
        nonlocal workspace_root
        with tempfile.TemporaryDirectory(prefix="cw-") as root:
            workspace_root = Path(root)
            try:
                yield
            finally:
                workspace_root = None
                if store is not None:
                    await app.state.codex_signin.close()
                await asyncio.gather(*(remove(k, s) for k, (s, _) in list(sessions.items())),
                                     *(evict(owner).close() for owner in list(idle)))

    app = FastAPI(title="CliWeave", lifespan=lifespan)
    app.state.sessions = sessions
    app.state.idle_threads = idle
    app.state.store = store

    @app.middleware("http")
    async def authenticate(request, call_next):
        path = request.url.path
        management = path.startswith("/v0/management")
        key = management_key if management else api_key if path.startswith("/v1/") else None
        if management and (store is None or not management_key):
            return JSONResponse({"error": {"type": "management_disabled", "message": "Management interface is disabled"}}, status_code=404)
        if key:
            supplied = request.headers.get("authorization", "")
            supplied = supplied[7:] if supplied.startswith("Bearer ") else request.headers.get("x-api-key", "")
            if not secrets.compare_digest(supplied.encode(), key.encode()):
                return JSONResponse({"error": {"type": "authentication_error", "message": "Invalid gateway key"}}, status_code=401)
        return await call_next(request)

    @app.exception_handler(RequestError)
    async def request_error(request, exc):
        return JSONResponse({"type": "error", "error": {"type": exc.code, "message": str(exc)}},
                            status_code=exc.status, headers={"retry-after": "60"} if exc.status == 429 else None)

    @app.get("/health")
    async def health():
        from . import __version__
        return {"status": "ok", "app": "cliweave", "version": __version__, "active_sessions": len(sessions), "idle_threads": len(idle), "generation_verified": False}

    @app.get("/v1/models")
    async def models():
        names = store.models() if store is not None else [model]
        return {"object": "list", "data": [{"id": name, "object": "model", "type": "model", "display_name": name,
                "created": 0, "owned_by": "cliweave"} for name in names], "has_more": False}

    @app.post("/v1/messages")
    async def messages(request: Request):
        response, _ = await handle_messages(request)
        return response

    async def handle_messages(request, body=None, *, required=None, implicit_limit=False, cache_key=None):
        try:
            if body is None:
                raw = bytearray()
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > LIMIT:
                        raise RequestError(413, "request_too_large", "Request exceeds 8 MiB; model not started")
                    raw.extend(chunk)
                body = json.loads(raw)
            tools, choice, results = _validate(body, validated)
        except RequestError:
            raise
        except (ValueError, TypeError, KeyError, SchemaError) as exc:
            raise RequestError(400, "invalid_request_error", "Invalid request format; check messages, tools, system, and token limits") from exc
        scope = (body["model"], request.headers.get("x-session-id") or body.get("metadata", {}).get("user_id"))
        snapshot = readonly_snapshot(body, results, tools, choice)
        ids = set() if snapshot else {b["tool_use_id"] for b in results}
        previous = None
        if ids:
            for key, (candidate, owner) in sessions.items():
                if ids.isdisjoint(candidate.pending):
                    continue
                if previous is not None or owner != scope or candidate.pending != ids:
                    raise RequestError(409, "invalid_tool_result", "Tool IDs conflict with another pending request; no results sent")
                previous_key, previous = key, candidate
        # OpenAI's fallback budget is for new turns, not an explicit override of a live Messages turn.
        if implicit_limit and previous is not None:
            body["max_tokens"] = previous.http_controls[2]
        controls = _process_controls(body)
        continuing = False
        if previous is not None:
            if required is not None and previous.target != required:
                raise RequestError(409, "history_target_unavailable", "History target does not match the active native session; no tool results sent")
            if previous.lock.locked():
                raise RequestError(409, "native_session_busy", "This session already has a request in flight")
            if previous.exit_code() is None:
                before = previous.http_controls
                if (controls[0], *controls[2:]) != (before[0], *before[2:]):
                    _log_control_change(before, controls)
                    changed = [name for i, name in ((0, "system"), (2, "max_tokens"), (3, "effort"))
                               if controls[i] != before[i]]
                    raise RequestError(400, "continuation_control_changed",
                                       f"The active native process cannot update {', '.join(changed)}; no tool results sent")
                continuing = _catalog(tools) == _catalog(previous.tools) and choice == previous.choice
                if not continuing and store is not None:
                    # Changing the catalog is not permission to switch providers. Recheck the route and plugin rules.
                    required = previous.target
        # An ID-only result can resume its live waiter. Supplied assistant history must never be partial.
        if ids and (not continuing or any(m["role"] == "assistant" for m in body["messages"])) and not recoverable_history(body, results):
            raise RequestError(409, "invalid_tool_result", "Latest assistant tool calls and completed results must match one-to-one")
        owner = None
        if store is not None and not snapshot and _thread_reuse_enabled(request.headers):
            # A routing-only prompt_cache_key must never authorize access to a live thread.
            session_id = _routing_session(request.headers, body)
            if session_id and session_id.strip():
                owner = (scope, session_id, body.get("metadata", {}).get("user_id"),
                         request.headers.get("x-claude-code-session-id"))
        prefix = None
        reused = False
        discard = None
        if continuing:
            key, session = previous_key, previous
            if owner and getattr(session, "turn_owner", None) == owner:
                prefix = TurnPrefix(body, controls[0])
                if not prefix.prior or prefix.prior != session.answer_digest:
                    prefix = None
            updates = _system_context_updates(before, controls, body["messages"]) if controls != before else []
        else:
            if previous is None and len(sessions) >= max_sessions:
                raise RequestError(503, "session_capacity", "Active session limit reached; model not started")
            key = previous_key if previous is not None else uuid.uuid4().hex
            routing_session = _routing_session(request.headers, body, cache_key)
            target = SimpleNamespace(model=model)
            factory = ClaudeBridgeSession
            if store is not None:
                try:
                    # No await between this snapshot, selection and sessions[key] reservation.
                    live_load = Counter(s.target.account.id for s, _ in sessions.values())
                    target = store.select(body["model"], required=required, live_load=live_load, request_meta={
                        "max_tokens": body["max_tokens"], "message_count": len(body["messages"]),
                        "tool_count": len(tools), "stream": body.get("stream", False),
                    }, session_id=routing_session,
                        provider_error=lambda provider: request_option_error(body, provider))
                except UnsupportedRouteOption as exc:
                    raise RequestError(400, "unsupported_request_option", str(exc)) from exc
                except PluginDenied as exc:
                    raise RequestError(403, "plugin_denied", f"Blocked by plugin {exc}; model not started") from exc
                except ValueError as exc:
                    if required is not None:
                        raise RequestError(409, "history_target_unavailable", "Original account or model changed or is unavailable; history was not forwarded") from exc
                    raise RequestError(404, "model_not_found", str(exc)) from exc
                if target.account.provider == "codex":
                    from .codex_bridge import CodexBridgeSession
                    factory = CodexBridgeSession
                elif target.account.provider == "agy":
                    from .agy_bridge import AgyBridgeSession
                    factory = AgyBridgeSession
            if owner and target.account.provider == "codex" and hasattr(factory, "next_turn"):
                prefix = TurnPrefix(body, controls[0])
                if owner in idle:
                    candidate = evict(owner)
                    if (previous is None and not ids and candidate.target == target
                            and candidate.target.account.node_config == target.account.node_config
                            and candidate.http_controls[0] == controls[0] and candidate.http_controls[2:] == controls[2:]
                            and candidate.choice == choice and _catalog(candidate.tools) == _catalog(tools)
                            and prefix.user_turn() and candidate.answer_digest == prefix.prior and candidate.reusable()):
                        reused = True
                    else:
                        discard = candidate
            if previous is None and len(sessions) + len(idle) >= max_sessions:
                discard = evict(next(iter(idle)))
            session = candidate if reused else factory(target, timeout=timeout)
            if not reused and workspace_root is not None:
                # Anonymous requests keep weighted routing; reuse only empty path slots on the selected target.
                identity = [body["model"], routing_session, target.model]
                if not routing_session:
                    identity.append(scope[1])
                if store is not None:
                    identity.extend([target.account.id, target.registered_at])
                slot = hashlib.blake2b(json.dumps(identity).encode(), key=workspace_key, digest_size=16)
                session.workspace_path = workspace_root / slot.hexdigest()
            # Reserve both the slot and IDs before awaiting shutdown, startup or model output.
            session.pending.update(ids)
            sessions[key] = (session, scope)
        session.http_controls = controls
        if prefix is not None or getattr(session, "turn_owner", None):
            session.turn_owner = owner if prefix is not None else None
        if previous is not None and previous.timer:
            previous.timer.cancel()
            previous.timer = None
        await session.lock.acquire()
        try:
            async with asyncio.timeout(timeout):
                if discard is not None:
                    await discard.close()
                if reused:
                    first = await session.next_turn(body, prefix.tail)
                elif continuing:
                    session.tool_seen = False
                    session.continuation(_continuation_body(body, updates))
                    for result in results:
                        content = result.get("content", "")
                        if isinstance(content, str):
                            content = [{"type": "text", "text": content}]
                        await session.send({"id": result["tool_use_id"], "content": content,
                                            "is_error": result.get("is_error", False)})
                    first = await session.prefetch()
                else:
                    if previous is not None:
                        await previous.close()
                    first = await session.start(body)
                if first.get("type") != "ready":
                    if store is not None:
                        store.note_result(session.target, error=first)
                        store.observe_session(session)
                    raise _error(first)
        except BaseException as exc:
            if session.lock.locked():
                session.lock.release()
            await remove(key, session)
            if store is not None:
                store.record(session.target, "start_failed")
            if isinstance(exc, (OSError, ValueError, TypeError, TimeoutError)) and not isinstance(exc, RequestError):
                raise RequestError(502, "native_failed", "Native session cannot start or continue; no replay") from exc
            raise
        response_id = "msg_" + uuid.uuid4().hex
        base = {"id": response_id, "type": "message", "role": "assistant", "model": body["model"],
                "content": [], "stop_reason": None, "stop_sequence": None, "usage": _usage(None)}
        parked = False

        async def events():
            nonlocal parked
            outcome, measured_usage = "failed", None
            index, opened = 0, False
            answer = []
            keep = False
            deadline = time.monotonic() + timeout
            yield {"type": "message_start", "message": base}
            try:
                while time.monotonic() < deadline:
                    event = await session.event(deadline)
                    kind = event.get("type")
                    if kind == "alive":
                        yield {"type": "ping"}
                    elif kind == "text":
                        if prefix is not None:
                            answer.append(event["text"])
                        if not opened:
                            yield {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}}
                            opened = True
                        yield {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": event["text"]}}
                    elif kind in {"tool", "done"}:
                        if opened:
                            yield {"type": "content_block_stop", "index": index}
                            index += 1
                            opened = False
                        if kind == "tool":
                            if event.get("name") not in {t["name"] for t in tools} or choice["type"] == "none" or (
                                    choice["type"] == "tool" and choice["name"] != event.get("name")):
                                raise ValueError("Undeclared or forbidden tool")
                            session.tool_seen = True
                            yield {"type": "content_block_start", "index": index, "content_block": {
                                "type": "tool_use", "id": event["id"], "name": event["name"], "input": {}}}
                            yield {"type": "content_block_delta", "index": index, "delta": {
                                "type": "input_json_delta", "partial_json": json.dumps(event["input"], ensure_ascii=False)}}
                            yield {"type": "content_block_stop", "index": index}
                            if prefix is not None:
                                session.answer_digest = prefix.answered(answer, event)
                            session.pending = {event["id"]}
                            session.lock.release()
                            session.timer = asyncio.get_running_loop().call_later(timeout, expire, key, session)
                            parked = True
                            stop = "tool_use"
                        else:
                            keep = (prefix is not None and bool(answer) and event.get("status") == "success"
                                    and event.get("stop_reason") == "end_turn" and session.reusable()
                                    and len(idle) < min(4, max_sessions) and owner not in idle)
                            if not keep:
                                await session.wait_runner(5)
                            if (not keep and not session.completed(event)) or choice["type"] in {"any", "tool"} and not session.tool_seen:
                                raise ValueError("Terminal state did not satisfy the success or tool call contract")
                            stop = event.get("stop_reason") or "end_turn"
                        outcome = "tool_use" if kind == "tool" else "success"
                        measured_usage = event.get("usage")
                        yield {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                               "usage": _usage(measured_usage)}
                        if (keep and owner not in idle and len(idle) < min(4, max_sessions)
                                and session.reusable() and key in sessions):
                            session.answer_digest = prefix.answered(answer, event)
                            session.pending.clear()
                            sessions.pop(key)
                            session.lock.release()
                            idle[owner] = session
                            session.timer = asyncio.get_running_loop().call_later(min(timeout, THREAD_REUSE_TTL), retire, owner)
                            parked = True
                        yield {"type": "message_stop"}
                        return
                    elif kind == "error":
                        if store is not None:
                            store.note_result(session.target, error=event)
                        raise _error(event)
                    else:
                        raise ValueError("Unknown model event")
                raise TimeoutError("Model response timed out")
            finally:
                if store is not None:
                    store.record(session.target, outcome, measured_usage)
                    store.observe_session(session)
                    if outcome == "success":
                        store.note_result(session.target, success=True)
                if not parked:
                    if session.lock.locked():
                        session.lock.release()
                    await remove(key, session)

        iterator = events()
        selected = session.target if store is not None else None
        headers = {"x-cliweave-provider": getattr(session.target, "provider", "claude-official")}
        if getattr(session.target, "account", None):
            headers["x-cliweave-account"] = session.target.account.id
            headers["x-cliweave-token-limit"] = "native" if session.target.account.provider == "claude" else "advisory"
        if prefix is not None:
            headers["x-cliweave-thread"] = "continued" if continuing else "reused" if reused else "fresh"
        if session.served_model:
            headers["x-cliweave-model"] = session.served_model
        if body.get("stream"):
            async def stream():
                try:
                    async for event in iterator:
                        yield "event: " + event["type"] + "\ndata: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                except (ValueError, OSError, TimeoutError):
                    error = {"type": "error", "error": {"type": "native_stream_error", "message": "Native output failed; no cross-target replay"}}
                    yield "event: error\ndata: " + json.dumps(error, ensure_ascii=False) + "\n\n"
                finally:
                    await iterator.aclose()
                    if not parked:
                        await remove(key, session)
            return StreamingResponse(stream(), media_type="text/event-stream", headers=headers), selected
        payload = {**base, "content": []}
        fragments = {}
        try:
            async for event in iterator:
                kind = event["type"]
                if kind == "content_block_start":
                    payload["content"].append(dict(event["content_block"]))
                elif kind == "content_block_delta":
                    block, delta = payload["content"][event["index"]], event["delta"]
                    if delta["type"] == "text_delta":
                        block["text"] += delta["text"]
                    else:
                        fragments[event["index"]] = fragments.get(event["index"], "") + delta["partial_json"]
                elif kind == "message_delta":
                    payload.update(event["delta"])
                    payload["usage"] = event["usage"]
            for index, text in fragments.items():
                payload["content"][index]["input"] = json.loads(text)
            return JSONResponse(payload, headers=headers), selected
        except (ValueError, OSError, TimeoutError) as exc:
            if isinstance(exc, RequestError):
                raise
            raise RequestError(502, "native_failed", "Native output did not complete; no replay") from exc
        finally:
            await iterator.aclose()

    from .protocols import install_protocols
    install_protocols(app, handle_messages, RequestError)
    if store is not None:
        from .management import install_management
        install_management(app, store, RequestError)
    return app
