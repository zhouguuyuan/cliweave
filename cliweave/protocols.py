"""Explicit text and client-tool adaptation between Responses/Chat and Messages; never fabricate hidden state."""
from __future__ import annotations

import codecs
import json
import re
import time
import uuid

from _cliweave_stream_kernel import EventFrames as _EventFrames

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from .agent_ir import unwrap_codex_instructions
from .bridge import LIMIT, checked_image, request_option_error
from .response_history import visible_items
from .turn_stream import TurnStream

DATA_IMAGE = re.compile(r"data:(image/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/]+={0,2})", re.IGNORECASE)


class ProtocolError(ValueError):
    pass


def text_content(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise ProtocolError("Content must be text or text blocks")
    blocks = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") not in {"text", "input_text", "output_text"} or not isinstance(block.get("text"), str):
            raise ProtocolError("Only text and client tools are supported; images and other content blocks are unsupported")
        blocks.append({"type": "text", "text": block["text"]})
    return blocks


def tool_image(block):
    url = block.get("image_url")
    if not isinstance(url, str) or block.get("file_id") is not None:
        raise ProtocolError("Tool result images require an inline base64 data URL")
    match = DATA_IMAGE.fullmatch(url)
    if not match:
        raise ProtocolError("Tool result images require an inline base64 data URL; remote URLs and file IDs are not fetched")
    try:
        media_type, data = checked_image(match.group(1), match.group(2))
    except ValueError as exc:
        raise ProtocolError(str(exc)) from exc
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


def tool_content(content):
    """Responses tool outputs preserve ordered text and inline images without remote fetches."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise ProtocolError("Tool result content must be text or a list of content blocks")
    blocks = []
    for block in content:
        if not isinstance(block, dict):
            raise ProtocolError("Invalid tool result content block")
        if block.get("type") in {"text", "input_text", "output_text"} and isinstance(block.get("text"), str):
            blocks.append({"type": "text", "text": block["text"]})
        elif block.get("type") in {"input_image", "image_url"}:
            blocks.append(tool_image(block))
        else:
            raise ProtocolError("Tool result content supports text and inline data-URL images only")
    return blocks


def parse_arguments(value):
    try:
        result = json.loads(value) if isinstance(value, str) else value
    except ValueError as exc:
        raise ProtocolError("Tool arguments are not valid JSON") from exc
    if not isinstance(result, dict):
        raise ProtocolError("Tool arguments must be a JSON object")
    return result


def user_identity(body):
    metadata = body.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ProtocolError("metadata must be an object")
    user = body.get("user") or metadata.get("user_id")
    if user is not None and not isinstance(user, str):
        raise ProtocolError("Session user/user_id must be a string")
    return user


def frontend_session(headers, body):
    session = (headers.get("x-session-id") or headers.get("x-claude-code-session-id")
               or headers.get("session_id") or headers.get("session-id"))
    if session:
        return session
    user = user_identity(body)
    if isinstance(user, str) and user.lstrip().startswith("{"):
        try:
            session = json.loads(user).get("session_id")
            if isinstance(session, str) and session.strip():
                session.encode("utf-8")
                return session
        except (AttributeError, TypeError, ValueError, RecursionError):
            pass
    return None


def frontend_identity(headers, body):
    """Use equivalent native session headers for history and live-turn ownership."""
    session = frontend_session(headers, body)
    return session if session is not None else user_identity(body)


def coalesce_messages(messages):
    """Assemble consecutive assistant turns; pure tool results may merge, but new user question boundaries must remain distinct."""
    def blocks(content):
        return ([{"type": "text", "text": content}] if content else []) if isinstance(content, str) else list(content)

    def results_only(message):
        content = message["content"]
        return message["role"] == "user" and isinstance(content, list) and bool(content) and all(
            block.get("type") == "tool_result" for block in content)

    merged = []
    previous_results = False
    for message in messages:
        # A run of pure results stays pure. Never rescan the growing output for each new result.
        current_results = results_only(message)
        if merged and message["role"] == merged[-1]["role"] and (
                message["role"] == "assistant" or current_results and previous_results):
            previous = merged[-1]
            if isinstance(previous["content"], str):
                previous["content"] = blocks(previous["content"])
            previous["content"].extend(blocks(message["content"]))
        else:
            content = message["content"]
            merged.append({**message, "content": list(content) if isinstance(content, list) else content})
        previous_results = current_results
    return merged


def _responses_envelope(body):
    # 只把开头的开发者工具声明视为本轮配置，不让它进入可恢复历史。
    items = body.get("input")
    if not isinstance(items, list) or not items or not isinstance(items[0], dict) or items[0].get("type") != "additional_tools":
        return body
    declaration = items[0]
    tools = body.get("tools", [])
    if (declaration.get("role") != "developer" or declaration.keys() - {"type", "role", "id", "tools"}
            or not isinstance(declaration.get("tools"), list) or not isinstance(tools, list)
            or declaration.get("id") is not None and not isinstance(declaration["id"], str)):
        raise ProtocolError("Invalid developer additional_tools prefix")
    inputs = items[1:]
    if inputs and not body.get("instructions") and not body.get("previous_response_id"):
        match inputs[0]:
            case {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": str(text)} as block]}:
                clean = unwrap_codex_instructions(text)
                if clean != text:
                    if clean:
                        inputs[0] = {**inputs[0], "content": [{**block, "text": clean}]}
                    else:
                        inputs.pop(0)
    return {**body, "tools": tools + declaration["tools"], "input": inputs}


def normalize(body, protocol):
    if protocol == "responses" and isinstance(body, dict):
        return _normalize(_responses_envelope(body), protocol, ResponseToolContext())
    return _normalize(body, protocol)


def _tool_identity(kind, name, namespace):
    if not isinstance(name, str) or not name:
        raise ProtocolError("A non-empty tool name is required")
    if namespace is None:
        return name, kind
    if not isinstance(namespace, str) or not namespace:
        raise ProtocolError("Invalid tool namespace")
    return namespace + "/" + name, {"type": kind, "namespace": namespace, "name": name}


class ToolResultConflict(ProtocolError):
    pass


class ResponseToolContext:
    """按调用 ID 核对可见历史；只保留当前批次用于后续原生等待器校验。"""
    def __init__(self):
        self.catalog = {}
        self.calls = {}
        self.outputs = {}

    def call(self, call_id, identity):
        if self.outputs:
            self.calls.clear()
            self.outputs.clear()
        if not isinstance(call_id, str) or not call_id:
            raise ProtocolError("Tool calls require a non-empty call ID")
        if call_id in self.calls:
            raise ToolResultConflict("Duplicate call ID in one assistant tool batch")
        self.calls[call_id] = identity

    def output(self, call_id, identity):
        if not isinstance(call_id, str) or not call_id or call_id in self.outputs:
            raise ProtocolError("Tool result IDs must be unique non-empty strings")
        if call_id in self.calls and not self._compatible(self.calls[call_id], identity):
            raise ToolResultConflict("Tool result type, name or namespace differs from the supplied call")
        self.outputs[call_id] = identity

    @staticmethod
    def _compatible(call, output):
        if output is None:
            return True  # Chat 风格的结果没有 Responses 类型标签。
        kind, name, namespace = call
        output_kind, output_name, output_namespace = output
        return (output_kind == kind and output_name in (None, name)
                and output_namespace in (None, namespace))

    def matches(self, call_id, identity):
        return (self.calls.get(call_id, identity) == identity
                and self._compatible(identity, self.outputs[call_id]))


def _normalize(body, protocol, wire=None):
    if not isinstance(body, dict):
        raise ProtocolError("Request must be a JSON object")
    if error := request_option_error(body):
        raise ProtocolError(error)
    if protocol == "chat" and ("functions" in body or "function_call" in body):
        raise ProtocolError("Legacy Chat functions are unsupported; use tools and tool_calls")
    if "parallel_tool_calls" in body and type(body["parallel_tool_calls"]) is not bool:
        raise ProtocolError("parallel_tool_calls must be a boolean")
    if body.get("previous_response_id") or body.get("conversation"):
        raise ProtocolError("previous_response_id and server-side conversation are unsupported; provide the complete ordered history")
    if body.get("background"):
        raise ProtocolError("Background Responses are unsupported")
    if type(body.get("store", False)) is not bool:
        raise ProtocolError("store must be a boolean")
    stream_options = body.get("stream_options", {})
    if not isinstance(stream_options, dict) or type(stream_options.get("include_usage", False)) is not bool:
        raise ProtocolError("stream_options.include_usage must be a boolean")
    if (body.get("response_format", {}).get("type", "text") != "text"
            or body.get("text", {}).get("format", {}).get("type", "text") != "text"):
        raise ProtocolError("Enforced structured output formats are unsupported")
    if body.get("n", 1) != 1 or body.get("audio") or body.get("modalities", ["text"]) != ["text"]:
        raise ProtocolError("Only a single text response is supported")
    result = {"model": body.get("model"), "max_tokens": body.get("max_output_tokens", body.get("max_completion_tokens", body.get("max_tokens", 4096))),
              "stream": body.get("stream", False), "messages": [], "tools": [],
              "parallel_tool_calls": body.get("parallel_tool_calls", True)}
    mapping = wire.catalog if wire is not None else {}
    expanded = []
    for tool in body.get("tools", []):
        if isinstance(tool, dict) and tool.get("type") == "namespace" and protocol == "responses":
            namespace = tool.get("name")
            if not isinstance(namespace, str) or not namespace or not isinstance(tool.get("tools"), list):
                raise ProtocolError("Invalid namespace tool definition")
            for nested in tool["tools"]:
                if not isinstance(nested, dict):
                    raise ProtocolError("Invalid namespace tool definition")
                expanded.append((namespace, nested))
        else:
            expanded.append((None, tool))
    for namespace, tool in expanded:
        if not isinstance(tool, dict):
            raise ProtocolError("Invalid tool definition")
        kind = tool.get("type", "function")
        spec = tool.get("function", {}) if protocol == "chat" else tool
        if protocol == "chat" and kind != "function":
            raise ProtocolError("Chat supports only function tools")
        if kind not in ("function", "custom") or not isinstance(spec, dict):
            raise ProtocolError("Only function/custom client tools are supported; namespace/server tools require explicit adaptation")
        if spec.get("strict") is not None and (type(spec["strict"]) is not bool or spec["strict"]):
            raise ProtocolError("Native strict tool generation guarantees are unsupported; post-hoc validation is not a substitute")
        name, identity = _tool_identity(kind, spec.get("name"), namespace)
        if name in mapping:
            raise ProtocolError("Duplicate or ambiguous tool name; no tools registered")
        mapping[name] = identity
        schema = ({"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"], "additionalProperties": False}
                  if kind == "custom" else spec.get("parameters", {"type": "object", "properties": {}}))
        description = spec.get("description", "")
        if kind == "custom" and spec.get("format") is not None:
            format_ = spec["format"]
            if not isinstance(format_, dict) or format_.get("type") != "text":
                raise ProtocolError("Native custom grammar constraints are unsupported; descriptive prompting is not a substitute")
        result["tools"].append({"name": name, "description": description, "input_schema": schema})
    choice = body.get("tool_choice", "auto")
    if isinstance(choice, str):
        if choice not in {"auto", "none", "required"}:
            raise ProtocolError("tool_choice is invalid")
        result["tool_choice"] = {"type": "any" if choice == "required" else choice}
    elif isinstance(choice, dict):
        if protocol == "chat":
            spec = choice.get("function")
            if (choice.keys() != {"type", "function"} or choice["type"] != "function"
                    or not isinstance(spec, dict) or spec.keys() != {"name"}):
                raise ProtocolError("Chat tool_choice requires a named function")
        else:
            if choice.keys() - {"type", "name", "namespace"}:
                raise ProtocolError("Responses tool_choice requires a top-level tool name")
            spec = choice
        key, identity = _tool_identity(choice.get("type"), spec.get("name"), spec.get("namespace"))
        if choice.get("type") not in ("function", "custom") or mapping.get(key) != identity:
            raise ProtocolError("tool_choice must match the declared tool type, namespace and name")
        result["tool_choice"] = {"type": "tool", "name": key}
    else:
        raise ProtocolError("tool_choice is invalid")
    system = []
    if protocol == "responses":
        if body.get("instructions"):
            if not isinstance(body["instructions"], str):
                raise ProtocolError("instructions must be text")
            system.append(body["instructions"])
        inputs = body.get("input")
        if isinstance(inputs, str):
            inputs = [{"role": "user", "content": inputs}]
        elif isinstance(inputs, list):
            inputs = list(visible_items(inputs))
    else:
        inputs = body.get("messages")
    if not isinstance(inputs, list) or not inputs:
        raise ProtocolError("Complete non-empty input history is required")
    for item in inputs:
        if not isinstance(item, dict):
            raise ProtocolError("Invalid history item")
        kind, role = item.get("type", "message"), item.get("role")
        if kind in {"function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output"} or role == "tool":
            if item.get("status") not in (None, "completed"):
                raise ProtocolError("Only completed client tool calls and outputs can be continued")
        if kind in {"function_call", "custom_tool_call"}:
            args = {"input": item.get("input")} if kind == "custom_tool_call" else parse_arguments(item.get("arguments"))
            tool_name, _ = _tool_identity(kind, item.get("name"), item.get("namespace"))
            if wire is not None:
                wire.call(item.get("call_id"), (kind, item["name"], item.get("namespace")))
            result["messages"].append({"role": "assistant", "content": [{"type": "tool_use", "id": item.get("call_id"), "name": tool_name, "input": args}]})
        elif kind in {"function_call_output", "custom_tool_call_output"} or (kind == "message" and role == "tool"):
            chat_result = kind == "message" and role == "tool"
            output = item.get("content" if chat_result else "output")
            call_id = item.get("tool_call_id" if chat_result else "call_id")
            if wire is not None:
                identity = None if chat_result else (kind.removesuffix("_output"), item.get("name"), item.get("namespace"))
                wire.output(call_id, identity)
            content = text_content(output) if chat_result else tool_content(output)
            result["messages"].append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id,
                    "content": content, "is_error": item.get("is_error", False)}]})
        elif kind == "message" and role in {"user", "assistant", "system", "developer"}:
            if role == "assistant" and item.get("function_call") is not None:
                raise ProtocolError("Legacy Chat function_call history is unsupported; use tool_calls")
            raw_content = item.get("content", "")
            if raw_content is None and role == "assistant" and item.get("tool_calls"):
                raw_content = ""
            content = text_content(raw_content)
            if role in {"system", "developer"}:
                result["messages"].append({"role": "system", "content": content, "cliweave_original_role": role})
            else:
                if role == "assistant" and item.get("tool_calls"):
                    content = [{"type": "text", "text": content}] if isinstance(content, str) and content else list(content or [])
                    for call in item["tool_calls"]:
                        spec = call.get("function", {})
                        if wire is not None:
                            wire.call(call.get("id"), ("function_call", spec.get("name"), None))
                        content.append({"type": "tool_use", "id": call.get("id"), "name": spec.get("name"), "input": parse_arguments(spec.get("arguments"))})
                result["messages"].append({"role": role, "content": content})
        else:
            raise ProtocolError("Unsupported history item; hidden reasoning, cache, or server tool state cannot be imported")
    result["messages"] = coalesce_messages(result["messages"])
    result["system"] = "\n\n".join(system)
    user = user_identity(body)
    if user is not None:
        result["metadata"] = {"user_id": user}
    reasoning = body.get("reasoning")
    if reasoning is not None and not isinstance(reasoning, dict):
        raise ProtocolError("reasoning must be an object")
    effort = reasoning.get("effort") if reasoning is not None else None
    chat_effort = body.get("reasoning_effort")
    if effort is not None and chat_effort is not None and effort != chat_effort:
        raise ProtocolError("reasoning.effort conflicts with reasoning_effort")
    effort = effort if effort is not None else chat_effort
    if effort is not None:
        result["output_config"] = {"effort": effort}
    if error := request_option_error(result):
        raise ProtocolError(error)
    return result, mapping


def is_custom(mapping, name):
    value = mapping.get(name)
    return value.get("type") == "custom" if isinstance(value, dict) else value == "custom"


def call_identity(mapping, name):
    metadata = mapping.get(name)
    kind = "custom_tool_call" if is_custom(mapping, name) else "function_call"
    return (kind, metadata["name"], metadata["namespace"]) if isinstance(metadata, dict) else (kind, name, None)


def _start_item(block, custom):
    if block["type"] == "text":
        return {"id": "msg_" + uuid.uuid4().hex, "type": "message", "role": "assistant", "status": "in_progress", "content": []}
    kind, name, namespace = call_identity(custom, block["name"])
    identity = {"name": name, "namespace": namespace} if namespace else {"name": name}
    prefix, field = ("ctc_", "input") if kind == "custom_tool_call" else ("fc_", "arguments")
    return {"id": prefix + uuid.uuid4().hex, "type": kind, "call_id": block["id"], **identity,
            field: "", "status": "in_progress"}


def _complete_item(item, block, arguments=None):
    if item["type"] == "message":
        item["content"] = [{"type": "output_text", "text": block["text"], "annotations": []}]
    elif item["type"] == "custom_tool_call":
        item["input"] = block["input"].get("input", "")
    else:
        item["arguments"] = arguments if arguments is not None else json.dumps(block["input"], ensure_ascii=False)
    item["status"] = "completed"
    return item


def response_item(block, index, custom):
    return _complete_item(_start_item(block, custom), block)


def response_base(model, parallel_tool_calls=True):
    return {"id": "resp_" + uuid.uuid4().hex, "object": "response", "created_at": int(time.time()), "model": model,
            "status": "in_progress", "output": [], "error": None, "incomplete_details": None, "store": False,
            "parallel_tool_calls": bool(parallel_tool_calls)}


def openai_usage(raw):
    raw = raw if isinstance(raw, dict) else {}
    counts = {key: value for key, value in raw.items() if type(value) is int and value >= 0}
    inputs = sum(counts.get(key, 0) for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    outputs = counts.get("output_tokens", 0)
    result: dict = {"input_tokens": inputs, "output_tokens": outputs, "total_tokens": inputs + outputs}
    if "cache_read_input_tokens" in counts:
        result["input_tokens_details"] = {"cached_tokens": counts["cache_read_input_tokens"]}
    if "reasoning_tokens" in counts:
        result["output_tokens_details"] = {"reasoning_tokens": counts["reasoning_tokens"]}
    return result


def _response_result(base, reason, usage, output):
    status = "incomplete" if reason == "max_tokens" else "completed"
    return {**base, "status": status, "output": output,
            "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
            "usage": openai_usage(usage)}


def finish_response(base, payload, custom):
    output = [response_item(b, i, custom) for i, b in enumerate(payload["content"])]
    return _response_result(base, payload.get("stop_reason"), payload.get("usage"), output)


def _chat_usage(raw):
    usage = openai_usage(raw)
    result = {"prompt_tokens": usage["input_tokens"], "completion_tokens": usage["output_tokens"],
              "total_tokens": usage["total_tokens"]}
    if "input_tokens_details" in usage:
        result["prompt_tokens_details"] = usage["input_tokens_details"]
    if "output_tokens_details" in usage:
        result["completion_tokens_details"] = usage["output_tokens_details"]
    return result


def _chat_reason(reason, calls):
    return "length" if reason == "max_tokens" else "tool_calls" if calls else "stop"


def finish_chat(payload):
    calls = [{"id": b["id"], "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b["input"], ensure_ascii=False)}}
             for b in payload["content"] if b["type"] == "tool_use"]
    message = {"role": "assistant", "content": "".join(b["text"] for b in payload["content"] if b["type"] == "text") or None}
    if calls:
        message["tool_calls"] = calls
    return {"id": "chatcmpl_" + uuid.uuid4().hex, "object": "chat.completion", "created": int(time.time()), "model": payload["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": _chat_reason(payload.get("stop_reason"), calls)}],
            "usage": _chat_usage(payload.get("usage"))}


async def message_events(response):
    frames = _EventFrames(LIMIT)
    decoder = codecs.getincrementaldecoder("utf-8")()
    async for chunk in response.body_iterator:
        text = decoder.decode(chunk) if isinstance(chunk, bytes) else chunk
        for data in frames.feed(text):
            if data is None:
                raise ProtocolError("Upstream SSE frame exceeds size limit")
            event = json.loads(data)
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise ProtocolError("Invalid upstream SSE event structure")
            yield event
    decoder.decode(b"", final=True)
    if frames.incomplete():
        raise ProtocolError("Upstream SSE disconnected before a complete frame ended")


async def translate_stream(response, protocol, model, custom, *, base=None, on_complete=None, include_usage=False):
    base = base or response_base(model)
    usage, stop_reason = {}, None
    blocks, output_indices, fragments, items, tool_indices = {}, {}, {}, {}, {}
    call_ids = set()
    started = False
    sequence = 0
    native = isinstance(response, TurnStream)
    source = response.frames() if native else message_events(response)
    def encode(kind, **fields):
        nonlocal sequence
        row = {"type": kind, "sequence_number": sequence, **fields}
        sequence += 1
        return f"event: {kind}\ndata: {json.dumps(row, ensure_ascii=False)}\n\n"
    def chat(delta, finish=None):
        return "data: " + json.dumps({"id": base["id"].replace("resp_", "chatcmpl_"), "object": "chat.completion.chunk",
            "created": base["created_at"], "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            **({"usage": None} if include_usage else {})}, ensure_ascii=False) + "\n\n"
    def arguments_delta(index, value):
        if protocol == "responses":
            return encode("response.function_call_arguments.delta", item_id=items[index]["id"], output_index=output_indices[index], delta=value)
        return chat({"tool_calls": [{"index": tool_indices[index], "function": {"arguments": value}}]})
    try:
        if protocol == "responses":
            yield encode("response.created", response=dict(base))
            yield encode("response.in_progress", response=dict(base))
        else:
            yield chat({"role": "assistant"})
        async for event in source:
            kind = event["type"]
            if kind == "error":
                if protocol == "responses":
                    error = event.get("error")
                    message = error.get("message") if isinstance(error, dict) else None
                    yield encode("response.failed", response={**base, "status": "failed", "error": {
                        "code": "server_error", "message": message if isinstance(message, str) else "Native upstream failed; no successful terminal state returned"}})
                else:
                    yield "data: " + json.dumps({"error": event.get("error")}, ensure_ascii=False) + "\n\n"
                return
            if kind == "message_start":
                if started or event["message"].get("content"):
                    raise ProtocolError("Duplicate or non-empty message_start")
                started = True
                usage.update(event["message"].get("usage", {}))
            elif kind in {"content_block_start", "content_block_delta", "content_block_stop"}:
                index = event["index"]
                if not started or type(index) is not int or index < 0 or stop_reason is not None:
                    raise ProtocolError("Content block is outside an active message")
                if kind == "content_block_start":
                    if index in output_indices:
                        raise ProtocolError("Duplicate content block index")
                    block = dict(event["content_block"])
                    if block["type"] not in {"text", "tool_use"}:
                        raise ProtocolError("Target protocol cannot preserve this content block; it will not be silently discarded")
                    if block["type"] == "text":
                        if not isinstance(block["text"], str):
                            raise ProtocolError("Invalid text block type")
                    else:
                        if (not isinstance(block.get("id"), str) or not block["id"] or block["id"] in call_ids
                                or not isinstance(block.get("name"), str) or not block["name"] or not isinstance(block["input"], dict)):
                            raise ProtocolError("Invalid tool call identity or input")
                        call_ids.add(block["id"])
                        tool_indices[index] = len(tool_indices)
                        fragments[index] = []
                    blocks[index] = block
                    output_indices[index] = output_index = len(output_indices)
                    if protocol == "responses":
                        item = items[index] = _start_item(block, custom)
                        if block["type"] == "text":
                            fragments[index] = [block["text"]]
                        yield encode("response.output_item.added", output_index=output_index, item=item)
                        if block["type"] == "text":
                            yield encode("response.content_part.added", item_id=item["id"], output_index=output_index, content_index=0,
                                         part={"type": "output_text", "text": "", "annotations": []})
                    elif block["type"] == "tool_use":
                        yield chat({"tool_calls": [{"index": tool_indices[index], "id": block["id"], "type": "function", "function": {"name": block["name"], "arguments": ""}}]})
                    if block["type"] == "text" and block["text"]:
                        if protocol == "responses":
                            yield encode("response.output_text.delta", item_id=items[index]["id"], output_index=output_index, content_index=0, delta=block["text"], logprobs=[])
                        else:
                            yield chat({"content": block["text"]})
                    continue
                if index not in blocks:
                    raise ProtocolError("Content block is not open or is already closed")
                block, output_index = blocks[index], output_indices[index]
                if kind == "content_block_delta":
                    delta = event["delta"]
                    if delta["type"] == "text_delta" and block["type"] == "text":
                        if not isinstance(delta["text"], str):
                            raise ProtocolError("Invalid text delta")
                        # Chat 只发增量，不保留全文；Responses 只在块结束时合并一次。
                        if protocol == "responses":
                            fragments[index].append(delta["text"])
                            yield encode("response.output_text.delta", item_id=items[index]["id"], output_index=output_index, content_index=0,
                                         delta=delta["text"], logprobs=[])
                        else:
                            yield chat({"content": delta["text"]})
                    elif delta["type"] == "input_json_delta" and block["type"] == "tool_use":
                        if not isinstance(delta["partial_json"], str):
                            raise ProtocolError("Invalid tool argument delta")
                        fragments[index].append(delta["partial_json"])
                        if protocol == "chat" or items[index]["type"] == "function_call":
                            yield arguments_delta(index, delta["partial_json"])
                    else:
                        raise ProtocolError("Content delta cannot be preserved faithfully; it will not be presented as tool JSON")
                else:
                    del blocks[index]
                    arguments = None
                    if block["type"] == "tool_use":
                        arguments = "".join(fragments.pop(index))
                        if arguments:
                            block["input"] = json.loads(arguments)
                            if not isinstance(block["input"], dict):
                                raise ProtocolError("Tool input must be a JSON object")
                        elif protocol == "chat" or items[index]["type"] == "function_call":
                            arguments = json.dumps(block["input"], ensure_ascii=False)
                            yield arguments_delta(index, arguments)
                    elif protocol == "responses":
                        block["text"] = "".join(fragments.pop(index))
                    if protocol == "responses":
                        item = _complete_item(items[index], block, arguments)
                        if block["type"] == "text":
                            yield encode("response.output_text.done", item_id=item["id"], output_index=output_index, content_index=0, text=block["text"], logprobs=[])
                            yield encode("response.content_part.done", item_id=item["id"], output_index=output_index, content_index=0, part=item["content"][0])
                        elif item["type"] == "function_call":
                            yield encode("response.function_call_arguments.done", item_id=item["id"], output_index=output_index, arguments=item["arguments"])
                        else:
                            yield encode("response.custom_tool_call_input.delta", item_id=item["id"], output_index=output_index, delta=item["input"])
                            yield encode("response.custom_tool_call_input.done", item_id=item["id"], output_index=output_index, input=item["input"])
                        yield encode("response.output_item.done", output_index=output_index, item=item)
            elif kind == "message_delta":
                if not started or blocks:
                    raise ProtocolError("Message delta arrived before content blocks completed")
                reason = event["delta"].get("stop_reason")
                if reason is not None:
                    if reason not in {"end_turn", "stop_sequence", "tool_use", "max_tokens", "refusal"} or (stop_reason is not None and reason != stop_reason):
                        raise ProtocolError("Invalid or conflicting message stop reason")
                    stop_reason = reason
                # Native usage is a cumulative snapshot: replace reported fields without adding them or losing initial cache usage.
                usage.update(event.get("usage", {}))
            elif kind == "message_stop":
                if not started or blocks or not stop_reason or (stop_reason == "tool_use" and not tool_indices):
                    raise ProtocolError("Message did not satisfy the completion contract")
                if protocol == "responses":
                    final = _response_result(base, stop_reason, usage, list(items.values()))
                    if on_complete:
                        on_complete(final)
                    yield encode("response." + final["status"], response=final)
                else:
                    yield chat({}, _chat_reason(stop_reason, tool_indices))
                    if include_usage:
                        yield "data: " + json.dumps({"id": base["id"].replace("resp_", "chatcmpl_"), "object": "chat.completion.chunk",
                            "created": base["created_at"], "model": model, "choices": [], "usage": _chat_usage(usage)}) + "\n\n"
                    yield "data: [DONE]\n\n"
                return
            # ping and future independent events do not change content or completion status.
        raise ProtocolError("Upstream disconnected before message_stop")
    except (ValueError, KeyError, TypeError, AttributeError, OSError, UnicodeError):
        error = {"type": "protocol_conversion_error", "message": "Upstream stream is incomplete or cannot be converted faithfully; no successful terminal state returned"}
        if protocol == "responses":
            yield encode("response.failed", response={**base, "status": "failed", "error": {"code": "server_error", "message": error["message"]}})
        else:
            yield "data: " + json.dumps({"error": error}, ensure_ascii=False) + "\n\n"
    finally:
        await source.aclose()
        if native:
            await response.events.aclose()
        else:
            await response.body_iterator.aclose()


def install_protocols(app, execute, request_error):
    from .response_history import HistoryError, ResponseHistory
    history = ResponseHistory()
    app.state.response_history = history

    async def handle(request, protocol):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > LIMIT:
                raise request_error(413, "request_too_large", "Request exceeds 8 MiB")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
            del raw
            if not isinstance(body, dict):
                raise ProtocolError("Request must be a JSON object")
            owner = frontend_identity(request.headers, body)
            required, prefix, turn = None, (), None
            if protocol == "responses":
                incoming = _responses_envelope(body)
                body, required, prefix = history.restore(incoming, owner)
                if incoming.get("store") is True:
                    turn = {"model": body.get("model"), "store": True, "input": incoming.get("input", [])}
                else:
                    prefix = ()
                del incoming
            wire = ResponseToolContext() if protocol == "responses" else None
            normalized, custom = _normalize(body, protocol, wire)
            cache_key = body.get("prompt_cache_key")
            if cache_key is not None:
                if not isinstance(cache_key, str) or not cache_key.strip():
                    raise ProtocolError("prompt_cache_key must be a non-empty string")
                cache_key.encode("utf-8")
            if len(json.dumps(normalized, ensure_ascii=False).encode()) > LIMIT:
                raise request_error(413, "request_too_large", "Expanded ordered history exceeds 8 MiB; model not started")
        except ToolResultConflict as exc:
            raise request_error(409, "invalid_tool_result", str(exc)) from exc
        except HistoryError as exc:
            raise request_error(409, "invalid_previous_response", str(exc)) from exc
        except request_error:
            raise
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise request_error(400, "invalid_request_error", str(exc) if isinstance(exc, ProtocolError) else "Invalid protocol request format") from exc
        base = response_base(normalized["model"], normalized.get("parallel_tool_calls", True))
        base["store"] = turn is not None
        # Account binding stays process-local and is never accepted from request bodies or client headers.
        implicit_limit = not any(key in body for key in ("max_output_tokens", "max_completion_tokens", "max_tokens"))
        include_usage = body.get("stream_options", {}).get("include_usage", False)
        del body
        response, target = await execute(request, normalized, required=required, implicit_limit=implicit_limit,
                                         cache_key=cache_key, frontend=protocol, wire=wire)
        def completed(output):
            if turn is not None:
                output["store"] = bool(history.save(turn, output, owner, target=target, prefix=prefix))
                if output["store"]:
                    output["metadata"] = {"cliweave_history": "memory-visible-only", "cliweave_history_ttl_seconds": str(history.ttl)}
        if isinstance(response, TurnStream):
            return StreamingResponse(translate_stream(response, protocol, normalized["model"], custom, base=base,
                on_complete=completed if turn is not None else None, include_usage=include_usage),
                media_type="text/event-stream", headers=dict(response.headers))
        payload, headers = response
        output = finish_response(base, payload, custom) if protocol == "responses" else finish_chat(payload)
        if protocol == "responses":
            completed(output)
        return JSONResponse(output, headers=headers)

    @app.post("/v1/responses")
    async def responses(request: Request):
        return await handle(request, "responses")

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        return await handle(request, "chat")
