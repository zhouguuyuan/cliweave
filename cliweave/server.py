"""本机 Messages 上游：模型由官方 CLI 提供，工具和池策略由调用方持有。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import time
from types import SimpleNamespace
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from jsonschema import Draft202012Validator, SchemaError

from .bridge import ClaudeBridgeSession, LIMIT, importable_history


class RequestError(ValueError):
    def __init__(self, status, code, message):
        self.status, self.code = status, code
        super().__init__(message)


def _error(event):
    error = event.get("error", {})
    safe = event.get("safe_fallback") is True
    return RequestError(429 if safe else 502, "rate_limit_error" if safe else error.get("code", "native_failed"),
                        error.get("message", "原生模型未完成；不会重放"))


def _catalog(tools):
    return [{k: v for k, v in tool.items() if k != "cache_control"} for tool in tools]


def _validate(body):
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"]:
        raise ValueError("需要非空模型路由名称")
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
    system = body.get("system", [])
    if not isinstance(system, str) and not (isinstance(system, list) and all(
            isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) for b in system)):
        raise ValueError("system 须为文本系统指令")
    tools = body.get("tools", [])
    if not isinstance(tools, list):
        raise ValueError("tools 须为列表")
    names = set()
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"] or tool["name"] in names:
            raise ValueError("工具名称须为唯一非空字符串")
        if tool.get("type", "custom") != "custom":
            raise RequestError(400, "unsupported_server_tool", "独立服务只支持客户端工具；服务端工具须由宿主适配")
        if not isinstance(tool.get("input_schema"), dict):
            raise ValueError("客户端工具需要 input_schema")
        Draft202012Validator.check_schema(tool["input_schema"])
        names.add(tool["name"])
    choice = body.get("tool_choice", {"type": "auto"})
    if not isinstance(choice, dict) or choice.get("type") not in {"auto", "none", "any", "tool"}:
        raise ValueError("tool_choice 无效")
    if choice["type"] == "tool" and choice.get("name") not in names:
        raise ValueError("tool_choice 引用了未知工具")
    metadata = body.get("metadata", {})
    if not isinstance(metadata, dict) or metadata.get("user_id") is not None and not isinstance(metadata["user_id"], str):
        raise ValueError("metadata.user_id 须为字符串")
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
    return {key: value[key] if type(value.get(key)) is int and value[key] >= 0 else 0
            for key in ("input_tokens", "output_tokens")}


def create_app(model="claude-opus-5-5", timeout=600, max_sessions=4):
    if not 1 <= timeout <= 3600 or type(max_sessions) is not int or not 1 <= max_sessions <= 64:
        raise ValueError("超时须为1–3600秒，会话上限为1–64")
    sessions = {}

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

    @app.exception_handler(RequestError)
    async def request_error(request, exc):
        return JSONResponse({"type": "error", "error": {"type": exc.code, "message": str(exc)}},
                            status_code=exc.status, headers={"retry-after": "60"} if exc.status == 429 else None)

    @app.get("/health")
    async def health():
        return {"status": "ok", "active_sessions": len(sessions), "generation_verified": False}

    @app.get("/v1/models")
    async def models():
        return {"data": [{"id": model, "type": "model", "display_name": model}], "has_more": False}

    @app.post("/v1/messages")
    async def messages(request: Request):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > LIMIT:
                raise RequestError(413, "request_too_large", "请求超过8MiB；未启动模型")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
            tools, choice, results = _validate(body)
        except RequestError:
            raise
        except (ValueError, TypeError, KeyError, SchemaError) as exc:
            raise RequestError(400, "invalid_request_error", "请求格式无效；检查 messages、tools、system 和 token 上限") from exc
        scope = (body["model"], request.headers.get("x-session-id") or body.get("metadata", {}).get("user_id"))
        ids = {b["tool_use_id"] for b in results}
        matches = [(k, s) for k, (s, owner) in sessions.items() if results and owner == scope and s.pending == ids]
        if results and len(matches) != 1:
            if not (not matches and importable_history(body, results) and not any(owner == scope for _, owner in sessions.values())):
                raise RequestError(409, "invalid_tool_result", "没有唯一匹配的活动会话；不会重启或重放工具")
        if matches:
            key, session = matches[0]
            if session.lock.locked():
                raise RequestError(409, "native_session_busy", "同一会话已有在途请求")
            if _catalog(tools) != _catalog(session.tools) or choice != session.choice:
                raise RequestError(400, "tool_catalog_changed", "活动会话的工具或选择策略已变化；未发送结果")
        else:
            if len(sessions) >= max_sessions:
                raise RequestError(503, "session_capacity", "活动会话已达上限；未启动模型")
            key = uuid.uuid4().hex
            session = ClaudeBridgeSession(SimpleNamespace(model=model), timeout=timeout)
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
                    raise _error(first)
        except BaseException as exc:
            if session.lock.locked():
                session.lock.release()
            await remove(key, session)
            if isinstance(exc, (OSError, ValueError, TypeError, TimeoutError)) and not isinstance(exc, RequestError):
                raise RequestError(502, "native_failed", "原生会话无法启动或续接；不会重放") from exc
            raise
        response_id = "msg_" + uuid.uuid4().hex
        base = {"id": response_id, "type": "message", "role": "assistant", "model": body["model"],
                "content": [], "stop_reason": None, "stop_sequence": None, "usage": _usage(None)}
        parked = False

        async def events():
            nonlocal parked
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
                        yield {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                               "usage": _usage(event.get("usage"))}
                        yield {"type": "message_stop"}
                        return
                    elif kind == "error":
                        raise _error(event)
                    else:
                        raise ValueError("未知模型事件")
                raise TimeoutError("模型响应超时")
            finally:
                if not parked:
                    if session.lock.locked():
                        session.lock.release()
                    await remove(key, session)

        iterator = events()
        headers = {"x-cliweave-provider": "claude-official"}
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
            return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)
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
            return JSONResponse(payload, headers=headers)
        except (ValueError, OSError, TimeoutError) as exc:
            if isinstance(exc, RequestError):
                raise
            raise RequestError(502, "native_failed", "原生输出未完成；不会重放") from exc
        finally:
            await iterator.aclose()

    return app
