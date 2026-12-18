"""Typed in-process turns; only the final HTTP adapter encodes SSE."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass


class EventChannel(asyncio.Queue):
    """Coalesce queued deltas without delaying the first or blocking control events."""

    MAX_CHARS = 2048
    MAX_PARTS = 64

    def __init__(self, window=128):
        super().__init__()
        self._credits = asyncio.BoundedSemaphore(window)
        self._tail: list[str] | None = None
        self._chars = 0

    def put_nowait(self, item):
        # A control event always ends the current batch, even if it is still queued.
        self._tail = None
        super().put_nowait(item)

    async def text(self, text: str):
        if not text:
            return
        tail = self._tail
        if tail is not None and len(tail) < self.MAX_PARTS and self._chars + len(text) <= self.MAX_CHARS:
            tail.append(text)
            self._chars += len(text)
            return
        for start in range(0, len(text), self.MAX_CHARS):
            await self._credits.acquire()
            part = text[start:start + self.MAX_CHARS]
            self._tail = [part]
            self._chars = len(part)
            super().put_nowait({"type": "text", "text": self._tail})

    def get_nowait(self):
        event = super().get_nowait()
        if event["type"] == "text":
            if event["text"] is self._tail:
                self._tail = None
            event["text"] = "".join(event["text"])
            self._credits.release()
        return event


@dataclass(slots=True)
class Text:
    value: str


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    arguments: dict

    def block(self):
        return {"type": "tool_use", "id": self.id, "name": self.name, "input": self.arguments}


@dataclass(slots=True)
class Stop:
    reason: str
    usage: dict


class Ping:
    pass


@dataclass(slots=True)
class TurnStream:
    base: dict
    headers: dict
    events: AsyncGenerator[Text | ToolCall | Stop | Ping, None]

    async def collect(self):
        blocks, text = [], []
        async with aclosing(self.events):
            async for event in self.events:
                if isinstance(event, Text):
                    text.append(event.value)
                elif not isinstance(event, Ping):
                    if text:
                        blocks.append({"type": "text", "text": "".join(text)})
                        text.clear()
                    if isinstance(event, ToolCall):
                        blocks.append(event.block())
                    elif isinstance(event, Stop):
                        return {**self.base, "content": blocks, "stop_reason": event.reason, "usage": event.usage}
        raise ValueError("Missing turn stop")

    async def frames(self, *, split_arguments=False):
        # Only Messages SSE needs a separate JSON argument delta.
        index, opened = 0, False
        async with aclosing(self.events):
            yield {"type": "message_start", "message": self.base}
            async for event in self.events:
                if isinstance(event, Ping):
                    yield {"type": "ping"}
                    continue
                if isinstance(event, Text):
                    if not opened:
                        yield {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}}
                        opened = True
                    yield {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": event.value}}
                    continue
                if opened:
                    yield {"type": "content_block_stop", "index": index}
                    index += 1
                    opened = False
                if isinstance(event, ToolCall):
                    block = event.block()
                    if split_arguments:
                        block["input"] = {}
                    yield {"type": "content_block_start", "index": index, "content_block": block}
                    if split_arguments:
                        yield {"type": "content_block_delta", "index": index, "delta": {
                            "type": "input_json_delta", "partial_json": json.dumps(event.arguments, ensure_ascii=False)}}
                    yield {"type": "content_block_stop", "index": index}
                    index += 1
                elif isinstance(event, Stop):
                    yield {"type": "message_delta", "delta": {"stop_reason": event.reason, "stop_sequence": None},
                           "usage": event.usage}
                    yield {"type": "message_stop"}
                    return
        raise ValueError("Missing turn stop")

    async def sse(self):
        try:
            async with aclosing(self.frames(split_arguments=True)) as frames:
                async for event in frames:
                    yield "event: " + event["type"] + "\ndata: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        except (ValueError, OSError, TimeoutError):
            error = {"type": "error", "error": {"type": "native_stream_error", "message": "Native output failed; no cross-target replay"}}
            yield "event: error\ndata: " + json.dumps(error, ensure_ascii=False) + "\n\n"
