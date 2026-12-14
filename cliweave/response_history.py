"""Bounded short-lived visible Responses history, separate from provider hidden state or cross-process recovery."""
from __future__ import annotations

import json
import time
from collections import OrderedDict
from copy import deepcopy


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
        for key, value in list(self.entries.items()):
            if time.monotonic() - value["created"] >= self.ttl:
                self._drop(key)

    @staticmethod
    def items(value):
        return [{"role": "user", "content": value}] if isinstance(value, str) else value

    def expand(self, body, owner):
        self._expire()
        previous = body.get("previous_response_id")
        if not previous:
            return body
        row = self.entries.get(previous)
        if row is None or row["owner"] != owner:
            raise HistoryError("previous_response_id expired, was not stored, or belongs to another session; recovery will not be fabricated")
        if body.get("model", row["model"]) != row["model"]:
            raise HistoryError("previous_response_id cannot migrate across model aliases")
        inputs = self.items(body.get("input", []))
        if not isinstance(inputs, list):
            raise HistoryError("input must be text or ordered items")
        # Do not inherit tool policy or instructions; callers must supply this turn configuration explicitly, as in standard Responses.
        return {**body, "model": row["model"], "input": deepcopy(row["history"]) + inputs, "previous_response_id": None}

    def save(self, body, response, owner):
        if body.get("store") is not True or response.get("status") not in {"completed", "incomplete"}:
            return
        history = self.items(body.get("input", [])) + response["output"]
        size = len(json.dumps(history, ensure_ascii=False).encode())
        if size > self.max_bytes:
            return
        self._expire()
        key = response["id"]
        if key in self.entries:
            self._drop(key)
        self.entries[key] = {"owner": owner, "model": body["model"], "history": deepcopy(history), "size": size, "created": time.monotonic()}
        self.bytes += size
        while len(self.entries) > self.max_entries or self.bytes > self.max_bytes:
            self._drop(next(iter(self.entries)))
        return True
