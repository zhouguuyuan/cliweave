"""Exact visible-history matching for opt-in, process-local Codex turns."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from .agent_ir import stable_json
from .bridge import prompt_json, prompt_messages


def _extend(state, messages):
    for message in prompt_messages(messages):
        # Match pending-call semantics on the projected blocks, not the caller's payload.
        if message["role"] == "assistant":
            for block in message["content"]:
                if block["type"] == "tool_use" and "input" in block:
                    block["input"] = stable_json(block["input"])
        elif message["role"] == "user" and isinstance(message["content"], list):
            # Chat and Responses supply the success default that Messages may omit.
            for block in message["content"]:
                if block["type"] == "tool_result" and "status" not in block and block.get("is_error") is False:
                    del block["is_error"]
        state.update(prompt_json(message).encode())
        state.update(b"\n")


class CodexTurnUsage:
    """Measure a completed native turn, not each HTTP fragment of its tool loop."""

    def __init__(self, previous, prefix_status, deferred):
        mode = 'reused' if previous is not None else prefix_status or 'fresh'
        self.group = mode + ('/deferred' if deferred else '/full')
        self.start = previous.end if previous is not None else (0, 0, 0)
        self.end = None
        self.calls = self.searches = 0

    def tool(self, name):
        self.calls += 1
        self.searches += name == 'ToolSearch'
        # A report before this tool cannot cover the subsequent sampling step.
        self.end = None

    def observe(self, total):
        self.end = None
        if isinstance(total, dict):
            values = tuple(total.get(k) for k in ('inputTokens', 'cachedInputTokens', 'outputTokens'))
            if all(type(v) is int and v >= 0 for v in values) and values[1] <= values[0]:
                self.end = values

    def record(self, groups):
        row = groups.setdefault(self.group, dict(completed=0, measured=0, input_tokens=0,
            cached_input_tokens=0, output_tokens=0, tool_calls=0, search_calls=0))
        row['completed'] += 1
        row['tool_calls'] += self.calls
        row['search_calls'] += self.searches
        if self.start is None or self.end is None:
            return
        total, cached, output = (new - old for new, old in zip(self.end, self.start))
        if total > 0 and 0 <= cached <= total and output >= 0:
            row['measured'] += 1
            row['input_tokens'] += total
            row['cached_input_tokens'] += cached
            row['output_tokens'] += output


@dataclass(frozen=True)
class IdleThreadKey:
    owner: tuple
    history: bytes | None
    limits: tuple
    # Compare the validated mappings exactly, without serializing a large catalog again.
    choice: dict = field(hash=False, repr=False)
    catalog: dict = field(hash=False, repr=False)


class TurnPrefix:
    """Only retain a digest across turns, not another copy of the visible transcript."""

    def __init__(self, body, comparable_system, *, pending=None):
        messages = body["messages"]
        match messages:
            case [{"role": "user", "content": [{"type": "tool_result"}]}] if pending is not None:
                # Only the verified live waiter can supply the omitted prefix.
                self.state = pending.copy()
                self.prior = pending.digest()
                self.tail = messages
            case _:
                cut = next((i + 1 for i in range(len(messages) - 1, -1, -1)
                            if messages[i]["role"] == "assistant"), 0)
                self.state = hashlib.sha256(prompt_json(comparable_system).encode() + b"\n")
                _extend(self.state, messages[:cut])
                self.prior = self.state.digest() if cut else None
                self.tail = messages[cut:]
        _extend(self.state, self.tail)

    def user_turn(self):
        if not self.prior or not any(m["role"] == "user" and m["content"] for m in self.tail):
            return False
        for message in self.tail:
            content = message["content"]
            if isinstance(content, list) and any(block["type"] != "text" for block in content):
                return False
        return True

    def answered(self, fragments, event):
        content = [{"type": "text", "text": "".join(fragments)}] if fragments else []
        if event["type"] == "tool":
            content.append({"type": "tool_use", **{k: event[k] for k in ("id", "name", "input")}})
        _extend(self.state, [{"role": "assistant", "content": content}])
        return self.state
