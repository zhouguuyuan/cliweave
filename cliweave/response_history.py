"""Bounded short-lived visible Responses history, separate from provider hidden state or cross-process recovery."""
from __future__ import annotations

import json
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass


class HistoryError(ValueError):
    pass


def visible_items(items):
    """Project Responses reasoning onto its public summary before either prompting or storage."""
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "reasoning":
            yield item
            continue
        summary = item.get("summary", [])
        if not isinstance(summary, list) or any(not isinstance(block, dict) or block.get("type") != "summary_text"
                or not isinstance(block.get("text"), str) for block in summary):
            raise ValueError("Invalid reasoning summary")
        if summary:
            yield {"role": "assistant", "content": [{"type": "output_text", "text": block["text"]} for block in summary]}


def _blank_message(item):
    # 只识别空文本消息。空工具结果有实际含义，其他格式交给协议解码器校验。
    if (not isinstance(item, dict) or item.get("type", "message") != "message"
            or item.get("role") not in ("user", "assistant", "developer", "system")
            or item.get("role") == "assistant" and item.get("tool_calls")):
        return False
    content = item.get("content", "")
    if isinstance(content, str):
        return not content.strip()
    return isinstance(content, list) and all(
        isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text")
        and isinstance(block.get("text"), str) and not block["text"].strip() for block in content)


def _fields(value, *keys):
    return {key: value[key] for key in keys if key in value}


def _snapshot_item(item):
    """仅保留重建可见历史需要的协议字段；不递归改写调用方的工具参数。"""
    kind = item.get("type", "message")
    if kind in ("function_call", "custom_tool_call"):
        payload = "arguments" if kind == "function_call" else "input"
        return _fields(item, "type", "id", "status", "call_id", "name", "namespace", payload)
    if kind in ("function_call_output", "custom_tool_call_output"):
        field = "output"
        saved = _fields(item, "type", "id", "status", "call_id", "is_error", field)
    else:
        field = "content"
        saved = _fields(item, "type", "id", "role", field)
        if item.get("role") == "tool":
            saved.update(_fields(item, "tool_call_id", "is_error", "status"))
        elif item.get("role") == "assistant" and item.get("tool_calls"):
            saved["tool_calls"] = [{**_fields(call, "id", "type"),
                                    "function": _fields(call["function"], "name", "arguments")}
                                   for call in item["tool_calls"]]
    if isinstance(saved.get(field), list):
        saved[field] = [_fields(block, "type", "image_url") if block.get("type") in ("input_image", "image_url")
                        else _fields(block, "type", "text") for block in saved[field]]
    return saved


@dataclass(frozen=True, slots=True)
class _Segment:
    data: bytes
    size: int

    def decode(self):
        return json.loads(zlib.decompress(self.data) if len(self.data) < self.size else self.data)


_PACK_AT = 32 * 1024


class ResponseHistory:
    def __init__(self, ttl=900, max_entries=128, max_bytes=32 * 1024 * 1024):
        self.ttl, self.max_entries, self.max_bytes = ttl, max_entries, max_bytes
        self.entries = OrderedDict()
        self.bytes = 0

    def _drop(self, key):
        row = self.entries.pop(key)
        self.bytes -= row["size"]

    def _expire(self):
        # Writes follow monotonic time; reads preserve order; replacements are removed then reinserted.
        now = time.monotonic()
        while self.entries:
            key = next(iter(self.entries))
            if now - self.entries[key]["created"] < self.ttl:
                break
            self._drop(key)

    @staticmethod
    def items(value):
        return [{"role": "user", "content": value}] if isinstance(value, str) else value

    def expand(self, body, owner):
        return self.restore(body, owner)[0]

    def restore(self, body, owner):
        self._expire()
        previous = body.get("previous_response_id")
        if previous is None:
            return body, None, ()
        if not isinstance(previous, str) or not previous.strip():
            raise HistoryError("previous_response_id must be a non-empty string")
        row = self.entries.get(previous)
        if row is None or row["owner"] != owner:
            raise HistoryError("previous_response_id expired, was not stored, or belongs to another session; recovery will not be fabricated")
        if body.get("model", row["model"]) != row["model"]:
            raise HistoryError("previous_response_id cannot migrate across model aliases")
        inputs = self.items(body.get("input", []))
        if not isinstance(inputs, list):
            raise HistoryError("input must be text or ordered items")
        # 不能让旧消息替空请求通过非空校验。先验证新增项，再展开已授权的历史。
        if all(_blank_message(item) for item in visible_items(inputs)):
            raise HistoryError("Continuation requires new visible input or a completed tool result")
        segments = row["segments"]
        history = segments[0].decode()
        for segment in segments[1:]:
            history.extend(segment.decode())
        history.extend(inputs)
        expanded = {**body, "model": row["model"], "input": history, "previous_response_id": None}
        return expanded, row["target"], segments

    def save(self, body, response, owner, *, target=None, prefix=()):
        """只编码本轮可见输入与输出；不可变前缀由 restore 提供，不来自请求字段。"""
        if body.get("store") is not True or response.get("status") not in {"completed", "incomplete"}:
            return
        incoming = body.get("input", [])
        items = self.items(incoming) if isinstance(incoming, str) else [_snapshot_item(item) for item in visible_items(incoming)]
        items.extend(response["output"])
        if not items:
            return
        data = json.dumps(items, ensure_ascii=False).encode()
        # 两个非空 JSON 数组拼接时，'][' 正好替换成 ', '。共享不减免每个快照的逻辑配额。
        size = sum(part.size for part in prefix) + len(data)
        if size > self.max_bytes:
            return
        self._expire()
        key = response["id"]
        if key in self.entries:
            self._drop(key)
        # 把短轮次合到未压缩的末段，避免长链需要逐轮解码。已封存的段永不重压。
        if prefix and prefix[-1].size < _PACK_AT and len(data) < _PACK_AT:
            data = b"".join((prefix[-1].data[:-1], b", ", data[1:]))
            prefix = prefix[:-1]
        logical = len(data)
        if logical >= _PACK_AT:
            packed = zlib.compress(data, level=1)
            if len(packed) < logical:
                data = packed
        self.entries[key] = {"owner": owner, "model": body["model"], "target": target,
                             "segments": (*prefix, _Segment(data, logical)), "size": size, "created": time.monotonic()}
        self.bytes += size
        while len(self.entries) > self.max_entries or self.bytes > self.max_bytes:
            self._drop(next(iter(self.entries)))
        return True
