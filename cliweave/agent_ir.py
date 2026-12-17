"""Caller-owned context and tool ABI. No HTTP, CLI or provider dependencies."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Literal

Frontend = Literal["messages", "responses", "chat"]
_CC_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."
_CC_HEADER = re.compile(
    r"x-anthropic-billing-header: cc_version=[\w.+-]+; cc_entrypoint=[\w.-]+;(?: cch=[\w.-]+;)?",
    re.ASCII,
)
_CODEX_IDENTITIES = {
    "You are Codex, based on GPT-5. You are running as a coding agent in the Codex CLI on a user's computer.",
    "You are Codex, a coding agent based on GPT-5. You are running in the Codex CLI on a user's computer.",
    "You are Codex, a coding agent based on GPT-5. You and the user share the same workspace and collaborate to achieve the user's goals.",
}


def _session_blocks(system, frontend):
    # Match only the exact leading client envelope, never project rules or history.
    if frontend == "messages" and isinstance(system, list) and len(system) >= 2:
        header, identity = system[:2]
        if (all(b.keys() <= {"type", "text", "cache_control"} for b in (header, identity))
                and _CC_HEADER.fullmatch(header["text"]) and identity["text"] == _CC_IDENTITY):
            return system[2:]
    if frontend == "responses" and isinstance(system, str):
        first, _, rest = system.partition("\n")
        if first.rstrip("\r") in _CODEX_IDENTITIES:
            return rest
    return system


@dataclass(frozen=True, slots=True)
class ContextItem:
    role: str
    content: str | list
    scope: Literal["conversation", "policy", "workspace", "runtime", "instruction"]

    @classmethod
    def decode(cls, message, frontend):
        role = message["role"]
        if frontend != "messages" and role == "system":
            role = message.get("cliweave_original_role", role)
        content = message["content"]
        if role not in ("system", "developer"):
            return cls(role, content, "conversation")
        text = content
        if isinstance(content, list) and len(content) == 1:
            text = content[0].get("text")
        # Scope is descriptive only. Text cannot grant permissions or elevate a role.
        if isinstance(text, str):
            for tag, scope in (("permissions instructions", "policy"), ("environment_context", "runtime"),
                               ("instructions", "workspace")):
                if text.startswith("<" + tag + ">") and text.endswith("</" + tag + ">"):
                    return cls(role, content, scope)
        return cls(role, content, "instruction")

    def message(self):
        result = {"role": self.role, "content": self.content}
        if self.scope not in ("instruction", "conversation"):
            result["caller_scope"] = self.scope
        return result


@dataclass(frozen=True, slots=True)
class AgentContext:
    origin: Frontend
    system: str | list
    items: tuple[ContextItem, ...]

    @classmethod
    def decode(cls, body, frontend: Frontend):
        return cls(frontend, _session_blocks(body.get("system", ""), frontend),
                   tuple(ContextItem.decode(message, frontend) for message in body["messages"]))

    def project(self, body):
        # Use the same projection for control matching and native prompts.
        result = {**body, "messages": [item.message() for item in self.items]}
        if "system" in body:
            result["system"] = self.system
        return result


def wire_name(name):
    # Reserve MCP prefix space and a disjoint namespace for encoded names.
    if re.fullmatch(r"[A-Za-z0-9_]{1,44}", name):
        return "cw_" + name
    label = re.sub("[^A-Za-z0-9_]", "_", name)[:21]
    return "cx_" + label + "_" + hashlib.blake2s(name.encode(), digest_size=10).hexdigest()


class ToolRegistry(dict):
    """One session, one caller. Only declared relay aliases can reach the caller."""

    def __init__(self, tools, choice, adapt):
        super().__init__()
        if choice["type"] == "none":
            return
        for original in sorted(tools, key=lambda t: t["name"]):
            name = original["name"]
            if choice["type"] == "tool" and name != choice["name"]:
                continue
            alias = wire_name(name)
            tool = adapt(original)
            if alias in self or tool["name"] != name:
                raise ValueError("Ambiguous caller tool identity")
            self[alias] = tool

    def native_tools(self):
        return [{"name": alias, "description": tool["name"] + ": " + tool.get("description", ""),
                 "inputSchema": json.loads(json.dumps(tool["input_schema"], sort_keys=True, ensure_ascii=False))}
                for alias, tool in self.items()]


def resolve_tool(registry, alias, arguments):
    from jsonschema import SchemaError, ValidationError, validate
    from referencing import Registry
    from referencing.exceptions import Unresolvable

    if not isinstance(alias, str) or alias not in registry or not isinstance(arguments, dict):
        raise ValueError("Undeclared or forbidden tool")
    tool = registry[alias]
    try:
        validate(arguments, tool["input_schema"], registry=Registry())
    except (ValidationError, SchemaError, Unresolvable) as exc:
        raise ValueError("Tool input does not match the caller schema") from exc
    return tool
