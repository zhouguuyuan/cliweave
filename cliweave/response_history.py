"""Bounded short-lived visible Responses history, separate from provider hidden state or cross-process recovery."""
from __future__ import annotations

import json
import time
import zlib
from collections import OrderedDict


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
        if not previous:
            return body, None
        if not isinstance(previous, str):
            raise HistoryError("previous_response_id must be a string")
        row = self.entries.get(previous)
        if row is None or row["owner"] != owner:
            raise HistoryError("previous_response_id expired, was not stored, or belongs to another session; recovery will not be fabricated")
        if body.get("model", row["model"]) != row["model"]:
            raise HistoryError("previous_response_id cannot migrate across model aliases")
        inputs = self.items(body.get("input", []))
        if not isinstance(inputs, list):
            raise HistoryError("input must be text or ordered items")
        # Tool policy and instructions are not inherited; callers specify this turn’s options as in standard Responses.
        data = row["history"]
        history = json.loads(zlib.decompress(data) if len(data) < row["size"] else data)
        history.extend(inputs)
        return {**body, "model": row["model"], "input": history, "previous_response_id": None}, row["target"]

    def save(self, body, response, owner, *, target=None):
        if body.get("store") is not True or response.get("status") not in {"completed", "incomplete"}:
            return
        # Reuse the immutable metering snapshot; do not store a mutable object tree; decode each continuation separately.
        items = list(visible_items(self.items(body.get("input", [])))) + response["output"]
        history = json.dumps(items, ensure_ascii=False).encode()
        if len(history) > self.max_bytes:
            return
        self._expire()
        key = response["id"]
        if key in self.entries:
            self._drop(key)
        # Apply capacity and eviction rules to uncompressed bytes; compression must not increase the recovery budget.
        size = len(history)
        if size >= 32 * 1024:
            packed = zlib.compress(history, level=1)
            if len(packed) < size:
                history = packed
        self.entries[key] = {"owner": owner, "model": body["model"], "target": target, "history": history,
                             "size": size, "created": time.monotonic()}
        self.bytes += size
        while len(self.entries) > self.max_entries or self.bytes > self.max_bytes:
            self._drop(next(iter(self.entries)))
        return True
