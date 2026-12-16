"""Bounded short-lived visible Responses history, separate from provider hidden state or cross-process recovery."""
from __future__ import annotations

import json
import time
import zlib
from collections import OrderedDict


class HistoryError(ValueError):
    pass


class ResponseHistory:
    def __init__(self, ttl=900, max_entries=128, max_bytes=32 * 1024 * 1024):
        self.ttl, self.max_entries, self.max_bytes = ttl, max_entries, max_bytes
        self.entries = OrderedDict()
        self.bytes = 0

    def _drop(self, key):
        row = self.entries.pop(key)
        self.bytes -= row["size"]

    def _expire(self):
        # 写入按单调时间排序，读取不改变顺序，替换会先删除再插入。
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
            raise HistoryError("previous_response_id 须为字符串")
        row = self.entries.get(previous)
        if row is None or row["owner"] != owner:
            raise HistoryError("previous_response_id expired, was not stored, or belongs to another session; recovery will not be fabricated")
        if body.get("model", row["model"]) != row["model"]:
            raise HistoryError("previous_response_id cannot migrate across model aliases")
        inputs = self.items(body.get("input", []))
        if not isinstance(inputs, list):
            raise HistoryError("input must be text or ordered items")
        # 不继承工具策略或 instructions；调用方应像标准 Responses 一样显式给出本轮配置。
        data = row["history"]
        history = json.loads(zlib.decompress(data) if len(data) < row["size"] else data)
        history.extend(inputs)
        return {**body, "model": row["model"], "input": history, "previous_response_id": None}, row["target"]

    def save(self, body, response, owner, *, target=None):
        if body.get("store") is not True or response.get("status") not in {"completed", "incomplete"}:
            return
        # 复用计量所需的不可变快照，不另存可变对象树；每次续接单独解码。
        items = self.items(body.get("input", [])) + response["output"]
        history = json.dumps(items, ensure_ascii=False).encode()
        if len(history) > self.max_bytes:
            return
        self._expire()
        key = response["id"]
        if key in self.entries:
            self._drop(key)
        # 按未压缩字节执行原容量/淘汰规则，不能因压缩率高而扩大恢复预算。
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
