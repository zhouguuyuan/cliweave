"""本机 Messages 上游：模型由官方 CLI 提供，工具和池策略由调用方持有。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from jsonschema import Draft202012Validator, SchemaError

from .bridge import (
    LIMIT,
    ClaudeBridgeSession,
    importable_history,
    readonly_snapshot,
    request_option_error,
)
from .protocols import coalesce_messages


class RequestError(ValueError):
    def __init__(self, status, code, message):
        self.status, self.code = status, code
        super().__init__(message)


def _error(event):
    error = event.get("error", {})
    safe = event.get("safe_fallback") is True
    return RequestError(429 if safe else 400 if error.get("code") == "unsupported_request_option" else 502,
                        "rate_limit_error" if safe else error.get("code", "native_failed"),
                        error.get("message", "原生模型未完成；不会重放"))


def _catalog(tools):
    return sorted(({k: v for k, v in tool.items() if k != "cache_control"} for tool in tools), key=lambda tool: tool["name"])


def _process_controls(body):
    system = body.get("system", "")
    text = system if isinstance(system, str) else "\n\n".join(block["text"] for block in system)
    inline = [(i, message.get("cliweave_original_role", "system"), message["content"])
              for i, message in enumerate(body["messages"]) if message["role"] == "system"]
    return text, inline, body["max_tokens"], body.get("output_config", {}).get("effort")


def _check_schema(schema, validated):
    if validated is None:
        Draft202012Validator.check_schema(schema)
        return
    # 只记住本应用中通过元模式校验的内容摘要，不保留调用方定义或任何执行授权。
    key = hashlib.blake2b(json.dumps(schema, separators=(",", ":")).encode(), digest_size=32).digest()
    if key in validated:
        validated.move_to_end(key)
        return
    Draft202012Validator.check_schema(schema)
    validated[key] = None
    if len(validated) > 512:
        validated.popitem(last=False)


def _validate(body, validated=None):
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"]:
        raise ValueError("需要非空模型路由名称")
    if error := request_option_error(body):
        raise RequestError(400, "unsupported_request_option", error)
    if type(body.get("max_tokens")) is not int or body["max_tokens"] <= 0:
        raise ValueError("max_tokens 须为正整数")
    if type(body.get("stream", False)) is not bool:
        raise ValueError("stream 须为布尔值")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("需要非空有序 messages")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {"user", "assistant", "system"}:
            raise ValueError("消息角色无效")
        content = message.get("content")
        if not isinstance(content, (str, list)) or isinstance(content, list) and any(
                not isinstance(b, dict) or not isinstance(b.get("type"), str) for b in content):
            raise ValueError("消息内容须为文本或内容块列表")
        if isinstance(content, list) and any(b["type"] == "tool_result" and b.get("status") is not None for b in content):
            raise RequestError(400, "unsupported_async_tool_result", "暂不支持异步工具状态；未消费结果或续接活动会话")
    system = body.get("system", [])
    if not isinstance(system, str) and not (isinstance(system, list) and all(
            isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) for b in system)):
        raise ValueError("system 须为文本系统指令")
    tools = body.get("tools", [])
    if not isinstance(tools, list):
        raise TypeError("tools 须为列表")
    names = set()
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"] or tool["name"] in names:
            raise ValueError("工具名称须为唯一非空字符串")
        if tool.get("type", "custom") != "custom":
            raise RequestError(400, "unsupported_server_tool", "独立服务只支持客户端工具；服务端工具须由宿主适配")
        if not isinstance(tool.get("input_schema"), dict):
            raise TypeError("客户端工具需要 input_schema")
        _check_schema(tool["input_schema"], validated)
        names.add(tool["name"])
    config = body.get("output_config", {})
    if not isinstance(config, dict) or config.get("effort") is not None and not isinstance(config["effort"], str):
        raise ValueError("output_config.effort 须为文本")
    choice = body.get("tool_choice", {"type": "auto"})
    if not isinstance(choice, dict) or choice.get("type") not in {"auto", "none", "any", "tool"}:
        raise ValueError("tool_choice 无效")
    if choice["type"] == "any" and not names:
        raise RequestError(400, "invalid_request_error", "tool_choice=any 需要至少一个工具；未启动模型")
    if choice["type"] == "tool" and choice.get("name") not in names:
        raise ValueError("tool_choice 引用了未知工具")
    metadata = body.get("metadata", {})
    if not isinstance(metadata, dict) or metadata.get("user_id") is not None and not isinstance(metadata["user_id"], str):
        raise ValueError("metadata.user_id 须为字符串")
    messages = body["messages"] = coalesce_messages(messages)
    last = max((i for i, m in enumerate(messages) if m["role"] == "assistant"), default=-1)
    results = [b for m in messages[last + 1:] if m["role"] == "user" and isinstance(m["content"], list)
               for b in m["content"] if b["type"] == "tool_result"]
    ids = [b.get("tool_use_id") for b in results]
    if any(not isinstance(i, str) or not i for i in ids) or len(ids) != len(set(ids)):
        raise ValueError("工具结果 ID 须为唯一非空字符串")
    for result in results:
        content = result.get("content", "")
        if not isinstance(content, (str, list)) or isinstance(content, list) and any(not isinstance(b, dict) for b in content):
            raise ValueError("工具结果内容无效")
        if type(result.get("is_error", False)) is not bool:
            raise ValueError("is_error 须为布尔值")
    return tools, choice, results


def _usage(value):
    value = value if isinstance(value, dict) else {}
    result = {key: value[key] if type(value.get(key)) is int and value[key] >= 0 else 0
              for key in ("input_tokens", "output_tokens")}
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens", "reasoning_tokens"):
        if type(value.get(key)) is int and value[key] >= 0:
            result[key] = value[key]
    return result


def create_app(model="claude-opus-5-5", timeout=600, max_sessions=4, *, store=None, api_key=None, management_key=None):
    if not 1 <= timeout <= 3600 or type(max_sessions) is not int or not 1 <= max_sessions <= 64:
        raise ValueError("超时须为1–3600秒，会话上限为1–64")
    if store is not None and (not api_key or not management_key or api_key == management_key):
        raise ValueError("多账号服务需要不同的推理密钥和管理密钥")
    sessions = {}
    validated = OrderedDict()

    async def remove(key, session):
        if sessions.get(key, (None,))[0] is session:
            sessions.pop(key)
        await session.close()

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await asyncio.gather(*(remove(k, s) for k, (s, _) in list(sessions.items())))

    app = FastAPI(title="CliWeave", lifespan=lifespan)
    app.state.sessions = sessions
    app.state.store = store

    @app.middleware("http")
    async def authenticate(request, call_next):
        path = request.url.path
        management = path.startswith("/v0/management")
        key = management_key if management else api_key if path.startswith("/v1/") else None
        if management and (store is None or not management_key):
            return JSONResponse({"error": {"type": "management_disabled", "message": "管理接口未启用"}}, status_code=404)
        if key:
            supplied = request.headers.get("authorization", "")
            supplied = supplied[7:] if supplied.startswith("Bearer ") else request.headers.get("x-api-key", "")
            if not secrets.compare_digest(supplied.encode(), key.encode()):
                return JSONResponse({"error": {"type": "authentication_error", "message": "网关密钥无效"}}, status_code=401)
        return await call_next(request)

    @app.exception_handler(RequestError)
    async def request_error(request, exc):
        return JSONResponse({"type": "error", "error": {"type": exc.code, "message": str(exc)}},
                            status_code=exc.status, headers={"retry-after": "60"} if exc.status == 429 else None)

    @app.get("/health")
    async def health():
        return {"status": "ok", "active_sessions": len(sessions), "generation_verified": False}

    @app.get("/v1/models")
    async def models():
        names = store.models() if store is not None else [model]
        return {"object": "list", "data": [{"id": name, "object": "model", "type": "model", "display_name": name,
                "created": 0, "owned_by": "cliweave"} for name in names], "has_more": False}

    @app.post("/v1/messages")
    async def messages(request: Request):
        response, _ = await handle_messages(request)
        return response

    async def handle_messages(request, body=None, *, required=None):
        try:
            if body is None:
                raw = bytearray()
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > LIMIT:
                        raise RequestError(413, "request_too_large", "请求超过8MiB；未启动模型")
                    raw.extend(chunk)
                body = json.loads(raw)
            tools, choice, results = _validate(body, validated)
        except RequestError:
            raise
        except (ValueError, TypeError, KeyError, SchemaError) as exc:
            raise RequestError(400, "invalid_request_error", "请求格式无效；检查 messages、tools、system 和 token 上限") from exc
        scope = (body["model"], request.headers.get("x-session-id") or body.get("metadata", {}).get("user_id"))
        snapshot = readonly_snapshot(body, results, tools, choice)
        ids = {b["tool_use_id"] for b in results}
        matches = [(k, s) for k, (s, owner) in sessions.items() if results and not snapshot and owner == scope and s.pending == ids]
        if results and not snapshot and len(matches) != 1 and not (
                not matches and importable_history(body, results) and not any(owner == scope for _, owner in sessions.values())):
            raise RequestError(409, "invalid_tool_result", "没有唯一匹配的活动会话；不会重启或重放工具")
        if matches:
            key, session = matches[0]
            if required is not None and session.target != required:
                raise RequestError(409, "history_target_unavailable", "历史与活动会话的原生目标不符；未发送工具结果")
            if session.lock.locked():
                raise RequestError(409, "native_session_busy", "同一会话已有在途请求")
            if _catalog(tools) != _catalog(session.tools) or choice != session.choice:
                raise RequestError(400, "tool_catalog_changed", "活动会话的工具或选择策略已变化；未发送结果")
            if _process_controls(body) != session.http_controls:
                raise RequestError(400, "continuation_control_changed", "活动原生进程暂不能更新 system、max_tokens 或 effort；未发送工具结果")
        else:
            if len(sessions) >= max_sessions:
                raise RequestError(503, "session_capacity", "活动会话已达上限；未启动模型")
            key = uuid.uuid4().hex
            target = SimpleNamespace(model=model)
            factory = ClaudeBridgeSession
            if store is not None:
                try:
                    target = store.select(body["model"], required=required)
                except ValueError as exc:
                    if required is not None:
                        raise RequestError(409, "history_target_unavailable", "原账号或模型已变更或不可用；历史未转发") from exc
                    raise RequestError(404, "model_not_found", str(exc)) from exc
                if target.account.provider == "codex":
                    from .codex_bridge import CodexBridgeSession
                    factory = CodexBridgeSession
                elif target.account.provider == "agy":
                    from .agy_bridge import AgyBridgeSession
                    factory = AgyBridgeSession
            session = factory(target, timeout=timeout)
            session.http_controls = _process_controls(body)
            sessions[key] = (session, scope)  # 首个 await 前占位，容量检查不会竞态超售。
        await session.lock.acquire()
        if session.timer:
            session.timer.cancel()
            session.timer = None
        try:
            async with asyncio.timeout(timeout):
                if matches:
                    session.tool_seen = False
                    session.continuation(body)
                    for result in results:
                        content = result.get("content", "")
                        if isinstance(content, str):
                            content = [{"type": "text", "text": content}]
                        await session.send({"id": result["tool_use_id"], "content": content,
                                            "is_error": result.get("is_error", False)})
                    session.pending.clear()
                    first = await session.prefetch()
                else:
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
                raise RequestError(502, "native_failed", "原生会话无法启动或续接；不会重放") from exc
            raise
        response_id = "msg_" + uuid.uuid4().hex
        base = {"id": response_id, "type": "message", "role": "assistant", "model": body["model"],
                "content": [], "stop_reason": None, "stop_sequence": None, "usage": _usage(None)}
        parked = False

        async def events():
            nonlocal parked
            outcome, measured_usage = "failed", None
            index, opened = 0, False
            deadline = time.monotonic() + timeout
            yield {"type": "message_start", "message": base}
            try:
                while time.monotonic() < deadline:
                    event = await session.event(deadline)
                    kind = event.get("type")
                    if kind == "alive":
                        yield {"type": "ping"}
                    elif kind == "text":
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
                                raise ValueError("未声明或禁止的工具")
                            session.tool_seen = True
                            session.pending.add(event["id"])
                            yield {"type": "content_block_start", "index": index, "content_block": {
                                "type": "tool_use", "id": event["id"], "name": event["name"], "input": {}}}
                            yield {"type": "content_block_delta", "index": index, "delta": {
                                "type": "input_json_delta", "partial_json": json.dumps(event["input"], ensure_ascii=False)}}
                            yield {"type": "content_block_stop", "index": index}
                            session.lock.release()
                            session.timer = asyncio.get_running_loop().call_later(timeout,
                                lambda: asyncio.create_task(remove(key, session)))
                            parked = True
                            stop = "tool_use"
                        else:
                            await session.wait_runner(5)
                            if not session.completed(event) or choice["type"] in {"any", "tool"} and not session.tool_seen:
                                raise ValueError("终态未满足成功或工具调用契约")
                            stop = event.get("stop_reason") or "end_turn"
                        outcome = "tool_use" if kind == "tool" else "success"
                        measured_usage = event.get("usage")
                        yield {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                               "usage": _usage(measured_usage)}
                        yield {"type": "message_stop"}
                        return
                    elif kind == "error":
                        if store is not None:
                            store.note_result(session.target, error=event)
                        raise _error(event)
                    else:
                        raise ValueError("未知模型事件")
                raise TimeoutError("模型响应超时")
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
        if session.served_model:
            headers["x-cliweave-model"] = session.served_model
        if body.get("stream"):
            async def stream():
                try:
                    async for event in iterator:
                        yield "event: " + event["type"] + "\ndata: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                except (ValueError, OSError, TimeoutError):
                    error = {"type": "error", "error": {"type": "native_stream_error", "message": "原生输出失败；未跨目标重放"}}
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
            raise RequestError(502, "native_failed", "原生输出未完成；不会重放") from exc
        finally:
            await iterator.aclose()

    from .protocols import install_protocols
    install_protocols(app, handle_messages, RequestError)
    if store is not None:
        from .management import install_management
        install_management(app, store, RequestError)
    return app
