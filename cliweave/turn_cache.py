"""Exact visible-history matching for opt-in, process-local Codex turns."""
from __future__ import annotations

import hashlib

from .bridge import prompt_json, prompt_messages, prompt_system


def _extend(state, messages):
    for message in prompt_messages(messages):
        state.update(prompt_json(message).encode())
        state.update(b"\n")


class TurnPrefix:
    """Only retain a digest across turns, not another copy of the visible transcript."""

    def __init__(self, body):
        messages = body["messages"]
        cut = next((i + 1 for i in range(len(messages) - 1, -1, -1)
                    if messages[i]["role"] == "assistant"), 0)
        self.state = hashlib.sha256(prompt_json(prompt_system(body.get("system", []))).encode() + b"\n")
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
        return self.state.digest()
