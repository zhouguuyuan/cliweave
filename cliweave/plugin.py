"""宿主无关的进程内模型插件契约；导入不依赖 FastAPI、Orchestra 或其他网关。"""
from __future__ import annotations

from typing import Protocol

from .accounts import Account

API_VERSION = "1"
PROVIDERS = ("claude", "codex", "agy")


class ModelSession(Protocol):
    async def start(self, body: dict) -> dict: ...
    async def prefetch(self) -> dict: ...
    async def event(self, deadline=None) -> dict: ...
    async def send(self, result: dict) -> None: ...
    def continuation(self, body: dict) -> None: ...
    def completed(self, event: dict) -> bool: ...
    async def wait_runner(self, timeout: float) -> None: ...
    async def close(self) -> None: ...


def describe():
    return {"api_version": API_VERSION, "backends": list(PROVIDERS), "standalone": True,
            "http_protocols": ["messages", "responses", "chat.completions"],
            "authentication_owner": "native_client", "tool_execution_owner": "host",
            "routing_owner": "host", "paid_fallback_owner": "host", "credentials_imported": False,
            "history_import": "ordered_visible_text_json", "hidden_state_migration": False,
            "events": ["text", "tool", "done", "error", "alive"],
            "account_failover_after_start": False}


def create_session(provider, target, timeout=600, *, connection=None, tool_adapter=None,
                   account_resolver=None, api_version=API_VERSION):
    if api_version != API_VERSION:
        raise ValueError(f"CliWeave 插件契约版本不兼容：需要 {API_VERSION}")
    if provider not in PROVIDERS:
        raise ValueError("未知 CliWeave 后端")
    profile = account_resolver(target) if account_resolver else getattr(target, "account", None)
    if profile is not None and not isinstance(profile, Account):
        # 宿主的账号引用不是实际供应商身份。只接受明确声明的本机默认引用；
        # auto/managed 必须由原所有者解析，绝不偷偷借用当前 HOME 的账号。
        expected = {"claude": "claude-code", "codex": "codex", "agy": "agy"}[provider]
        if not isinstance(profile, dict) or profile != {"mode": "configured", "ref": expected}:
            raise ValueError("宿主账号策略需要 account_resolver；不能把自动/隔离账号池替换成本机默认账号")
        profile = None
    if profile is not None and profile.provider != provider:
        raise ValueError("账号目录所属客户端与后端不匹配")
    if provider == "claude":
        from .bridge import ClaudeBridgeSession
        factory = ClaudeBridgeSession
    elif provider == "codex":
        from .codex_bridge import CodexBridgeSession
        factory = CodexBridgeSession
    else:
        from .agy_bridge import AgyBridgeSession
        factory = AgyBridgeSession
    return factory(target, timeout, connection=connection, tool_adapter=tool_adapter, account=profile)


def claude_backend(target, **host):
    return create_session("claude", target, **host)


def codex_backend(target, **host):
    return create_session("codex", target, **host)


def agy_backend(target, **host):
    return create_session("agy", target, **host)
