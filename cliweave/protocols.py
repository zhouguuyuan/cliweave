"""Responses/Chat 与 Messages 的显式文本、客户端工具适配；不伪造隐藏状态。"""
from __future__ import annotations

import json
import time
import uuid

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from .bridge import LIMIT


class ProtocolError(ValueError):
    pass


def text_content(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise ProtocolError("内容须为文本或文本块")
    blocks = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") not in {"text", "input_text", "output_text"} or not isinstance(block.get("text"), str):
            raise ProtocolError("暂只支持文本和客户端工具，不支持图片或其他内容块")
        blocks.append({"type": "text", "text": block["text"]})
    return blocks


def parse_arguments(value):
    try:
        result = json.loads(value) if isinstance(value, str) else value
    except ValueError as exc:
        raise ProtocolError("工具 arguments 不是有效 JSON") from exc
    if not isinstance(result, dict):
        raise ProtocolError("工具 arguments 须为 JSON 对象")
    return result


def normalize(body, protocol):
    if not isinstance(body, dict):
        raise ProtocolError("请求须为 JSON 对象")
    if body.get("previous_response_id") or body.get("conversation"):
        raise ProtocolError("不支持 previous_response_id 或服务端 conversation；请传完整有序历史")
    if body.get("background") or body.get("store") is True:
        raise ProtocolError("不支持后台或服务端持久化 Responses；请使用 store=false")
    if (body.get("response_format", {}).get("type", "text") != "text"
            or body.get("text", {}).get("format", {}).get("type", "text") != "text"):
        raise ProtocolError("暂不支持强制结构化输出格式")
    if body.get("n", 1) != 1 or body.get("audio") or body.get("modalities", ["text"]) != ["text"]:
        raise ProtocolError("仅支持单条文本响应")
    result = {"model": body.get("model"), "max_tokens": body.get("max_output_tokens", body.get("max_completion_tokens", body.get("max_tokens", 4096))),
              "stream": body.get("stream", False), "messages": [], "tools": []}
    mapping = {}
    expanded = []
    for tool in body.get("tools", []):
        if isinstance(tool, dict) and tool.get("type") == "namespace" and protocol == "responses":
            namespace = tool.get("name")
            if not isinstance(namespace, str) or not namespace or not isinstance(tool.get("tools"), list):
                raise ProtocolError("namespace 工具定义无效")
            for nested in tool["tools"]:
                if not isinstance(nested, dict):
                    raise ProtocolError("namespace 工具定义无效")
                expanded.append({**nested, "_namespace": namespace})
        else:
            expanded.append(tool)
    for tool in expanded:
        if not isinstance(tool, dict):
            raise ProtocolError("工具定义无效")
        kind = tool.get("type", "function")
        spec = tool.get("function", {}) if protocol == "chat" else tool
        if kind not in {"function", "custom"} or not isinstance(spec, dict) or not isinstance(spec.get("name"), str):
            raise ProtocolError("只支持 function/custom 客户端工具；namespace/服务端工具需显式适配")
        namespace = tool.get("_namespace")
        name = namespace + "/" + spec["name"] if namespace else spec["name"]
        mapping[name] = {"type": kind, "namespace": namespace, "name": spec["name"]} if namespace else kind
        schema = ({"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"], "additionalProperties": False}
                  if kind == "custom" else spec.get("parameters", {"type": "object", "properties": {}}))
        description = spec.get("description", "")
        if kind == "custom" and spec.get("format"):
            description += "\n调用方要求的原始输入格式：" + json.dumps(spec["format"], ensure_ascii=False)
        result["tools"].append({"name": name, "description": description, "input_schema": schema})
    choice = body.get("tool_choice", "auto")
    if isinstance(choice, str):
        if choice not in {"auto", "none", "required"}:
            raise ProtocolError("tool_choice 无效")
        result["tool_choice"] = {"type": "any" if choice == "required" else choice}
    elif isinstance(choice, dict):
        spec = choice.get("function", choice)
        result["tool_choice"] = {"type": "tool", "name": spec.get("name")}
    else:
        raise ProtocolError("tool_choice 无效")
    system = []
    if protocol == "responses":
        if body.get("instructions"):
            if not isinstance(body["instructions"], str):
                raise ProtocolError("instructions 须为文本")
            system.append(body["instructions"])
        inputs = body.get("input")
        if isinstance(inputs, str):
            inputs = [{"role": "user", "content": inputs}]
    else:
        inputs = body.get("messages")
    if not isinstance(inputs, list) or not inputs:
        raise ProtocolError("需要完整非空输入历史")
    for item in inputs:
        if not isinstance(item, dict):
            raise ProtocolError("历史条目无效")
        kind, role = item.get("type", "message"), item.get("role")
        if kind in {"function_call", "custom_tool_call"}:
            args = {"input": item.get("input")} if kind == "custom_tool_call" else parse_arguments(item.get("arguments"))
            tool_name = item.get("name")
            if item.get("namespace"):
                tool_name = item["namespace"] + "/" + tool_name
            result["messages"].append({"role": "assistant", "content": [{"type": "tool_use", "id": item.get("call_id"), "name": tool_name, "input": args}]})
        elif kind in {"function_call_output", "custom_tool_call_output"} or role == "tool":
            result["messages"].append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": item.get("call_id", item.get("tool_call_id")),
                                                                            "content": text_content(item.get("output", item.get("content", "")))}]})
        elif kind == "message" and role in {"user", "assistant", "system", "developer"}:
            raw_content = item.get("content", "")
            if raw_content is None and role == "assistant" and item.get("tool_calls"):
                raw_content = ""
            content = text_content(raw_content)
            if role in {"system", "developer"}:
                system.append(content if isinstance(content, str) else "\n".join(b["text"] for b in content))
            else:
                if role == "assistant" and item.get("tool_calls"):
                    content = [{"type": "text", "text": content}] if isinstance(content, str) and content else list(content or [])
                    for call in item["tool_calls"]:
                        spec = call.get("function", {})
                        content.append({"type": "tool_use", "id": call.get("id"), "name": spec.get("name"), "input": parse_arguments(spec.get("arguments"))})
                result["messages"].append({"role": role, "content": content})
        else:
            raise ProtocolError("不支持该历史条目；不能导入隐藏推理、缓存或服务端工具状态")
    # Responses 的多个函数输出属于同一个用户回合，合并后供会话匹配使用。
    merged = []
    for message in result["messages"]:
        if merged and message["role"] == merged[-1]["role"] and isinstance(message["content"], list) and isinstance(merged[-1]["content"], list):
            merged[-1]["content"].extend(message["content"])
        else:
            merged.append(message)
    result["messages"] = merged
    result["system"] = "\n\n".join(system)
    if isinstance(body.get("user"), str):
        result["metadata"] = {"user_id": body["user"]}
    effort = body.get("reasoning", {}).get("effort") if isinstance(body.get("reasoning", {}), dict) else None
    if effort:
        result["output_config"] = {"effort": effort}
    return result, mapping


def is_custom(mapping, name):
    value = mapping.get(name)
    return value.get("type") == "custom" if isinstance(value, dict) else value == "custom"


def response_item(block, index, custom):
    if block["type"] == "text":
        return {"id": "msg_" + uuid.uuid4().hex, "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": block["text"], "annotations": []}]}
    name = block["name"]
    metadata = custom.get(name)
    kind = metadata.get("type") if isinstance(metadata, dict) else metadata
    identity = {"name": metadata["name"], "namespace": metadata["namespace"]} if isinstance(metadata, dict) else {"name": name}
    if kind == "custom":
        return {"id": "ctc_" + uuid.uuid4().hex, "type": "custom_tool_call", "call_id": block["id"], **identity,
                "input": block["input"].get("input", ""), "status": "completed"}
    return {"id": "fc_" + uuid.uuid4().hex, "type": "function_call", "call_id": block["id"], **identity,
            "arguments": json.dumps(block["input"], ensure_ascii=False), "status": "completed"}


def response_base(model):
    return {"id": "resp_" + uuid.uuid4().hex, "object": "response", "created_at": int(time.time()), "model": model,
            "status": "in_progress", "output": [], "error": None, "incomplete_details": None, "store": False, "parallel_tool_calls": False}


def finish_response(base, payload, custom):
    usage = payload.get("usage", {})
    status = "incomplete" if payload.get("stop_reason") == "max_tokens" else "completed"
    return {**base, "status": status, "output": [response_item(b, i, custom) for i, b in enumerate(payload["content"])],
            "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
            "usage": {**usage, "total_tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0)}}


def finish_chat(payload):
    calls = [{"id": b["id"], "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b["input"], ensure_ascii=False)}}
             for b in payload["content"] if b["type"] == "tool_use"]
    message = {"role": "assistant", "content": "".join(b["text"] for b in payload["content"] if b["type"] == "text") or None}
    if calls:
        message["tool_calls"] = calls
    usage = payload.get("usage", {})
    return {"id": "chatcmpl_" + uuid.uuid4().hex, "object": "chat.completion", "created": int(time.time()), "model": payload["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "length" if payload.get("stop_reason") == "max_tokens" else "stop"}],
            "usage": {"prompt_tokens": usage.get("input_tokens", 0), "completion_tokens": usage.get("output_tokens", 0),
                      "total_tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0)}}


async def message_events(response):
    buffer = ""
    async for chunk in response.body_iterator:
        buffer += chunk.decode() if isinstance(chunk, bytes) else chunk
        while "\n\n" in buffer:
            frame, buffer = buffer.split("\n\n", 1)
            data = "\n".join(line[6:] for line in frame.splitlines() if line.startswith("data: "))
            if data:
                yield json.loads(data)


async def translate_stream(response, protocol, model, custom):
    base = response_base(model)
    payload = {"model": model, "content": [], "usage": {}, "stop_reason": None}
    fragments, item_ids, tool_indices = {}, {}, {}
    sequence = 0
    def encode(kind, **fields):
        nonlocal sequence
        row = {"type": kind, "sequence_number": sequence, **fields}
        sequence += 1
        return f"event: {kind}\ndata: {json.dumps(row, ensure_ascii=False)}\n\n"
    def chat(delta, finish=None):
        return "data: " + json.dumps({"id": base["id"].replace("resp_", "chatcmpl_"), "object": "chat.completion.chunk",
            "created": base["created_at"], "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}, ensure_ascii=False) + "\n\n"
    try:
        if protocol == "responses":
            yield encode("response.created", response=dict(base))
            yield encode("response.in_progress", response=dict(base))
        else:
            yield chat({"role": "assistant"})
        async for event in message_events(response):
            kind = event["type"]
            if kind == "error":
                if protocol == "responses":
                    yield encode("response.failed", response={**base, "status": "failed", "error": event.get("error")})
                else:
                    yield "data: " + json.dumps({"error": event.get("error")}, ensure_ascii=False) + "\n\n"
                return
            if kind == "content_block_start":
                index, block = event["index"], dict(event["content_block"])
                payload["content"].append(block)
                if block["type"] == "tool_use":
                    tool_indices[index] = len(tool_indices)
                    fragments[index] = ""
                if protocol == "responses":
                    item = response_item(block, index, custom)
                    item_ids[index] = item["id"]
                    item["status"] = "in_progress"
                    if block["type"] == "text":
                        item["content"] = []
                    elif item["type"] == "function_call":
                        item["arguments"] = ""
                    else:
                        item["input"] = ""
                    yield encode("response.output_item.added", output_index=index, item=item)
                    if block["type"] == "text":
                        yield encode("response.content_part.added", item_id=item["id"], output_index=index, content_index=0,
                                     part={"type": "output_text", "text": "", "annotations": []})
                elif block["type"] == "tool_use":
                    yield chat({"tool_calls": [{"index": tool_indices[index], "id": block["id"], "type": "function", "function": {"name": block["name"], "arguments": ""}}]})
            elif kind == "content_block_delta":
                index, delta = event["index"], event["delta"]
                if delta["type"] == "text_delta":
                    payload["content"][index]["text"] += delta["text"]
                    if protocol == "responses":
                        yield encode("response.output_text.delta", item_id=item_ids[index], output_index=index, content_index=0,
                                     delta=delta["text"], logprobs=[])
                    else:
                        yield chat({"content": delta["text"]})
                else:
                    fragments[index] += delta["partial_json"]
                    name = payload["content"][index]["name"]
                    if protocol == "responses" and not is_custom(custom, name):
                        yield encode("response.function_call_arguments.delta", item_id=item_ids[index], output_index=index, delta=delta["partial_json"])
                    elif protocol == "chat":
                        yield chat({"tool_calls": [{"index": tool_indices[index], "function": {"arguments": delta["partial_json"]}}]})
            elif kind == "content_block_stop":
                index = event["index"]
                block = payload["content"][index]
                if index in fragments:
                    block["input"] = json.loads(fragments[index])
                if protocol == "responses":
                    item = response_item(block, index, custom)
                    item["id"] = item_ids[index]
                    if block["type"] == "text":
                        yield encode("response.output_text.done", item_id=item["id"], output_index=index, content_index=0, text=block["text"], logprobs=[])
                        yield encode("response.content_part.done", item_id=item["id"], output_index=index, content_index=0, part=item["content"][0])
                    elif item["type"] == "function_call":
                        yield encode("response.function_call_arguments.done", item_id=item["id"], output_index=index, arguments=item["arguments"])
                    else:
                        yield encode("response.custom_tool_call_input.delta", item_id=item["id"], output_index=index, delta=item["input"])
                        yield encode("response.custom_tool_call_input.done", item_id=item["id"], output_index=index, input=item["input"])
                    yield encode("response.output_item.done", output_index=index, item=item)
            elif kind == "message_delta":
                payload["stop_reason"] = event["delta"]["stop_reason"]
                payload["usage"] = event.get("usage", {})
            elif kind == "message_stop":
                if protocol == "responses":
                    final = finish_response(base, payload, custom)
                    for i, item in enumerate(final["output"]):
                        item["id"] = item_ids[i]
                    yield encode("response." + final["status"], response=final)
                else:
                    yield chat({}, "tool_calls" if tool_indices else "length" if payload["stop_reason"] == "max_tokens" else "stop")
                    yield "data: [DONE]\n\n"
                return
    finally:
        await response.body_iterator.aclose()


def install_protocols(app, execute, request_error):
    async def handle(request, protocol):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > LIMIT:
                raise request_error(413, "request_too_large", "请求超过8MiB")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
            normalized, custom = normalize(body, protocol)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise request_error(400, "invalid_request_error", str(exc) if isinstance(exc, ProtocolError) else "协议请求格式无效") from exc
        response = await execute(request, normalized)
        if isinstance(response, StreamingResponse):
            return StreamingResponse(translate_stream(response, protocol, normalized["model"], custom),
                                     media_type="text/event-stream", headers=dict(response.headers))
        payload = json.loads(response.body)
        output = finish_response(response_base(normalized["model"]), payload, custom) if protocol == "responses" else finish_chat(payload)
        return JSONResponse(output, headers={k: v for k, v in response.headers.items() if k.lower() not in {"content-length", "content-type"}})

    @app.post("/v1/responses")
    async def responses(request: Request):
        return await handle(request, "responses")

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        return await handle(request, "chat")
