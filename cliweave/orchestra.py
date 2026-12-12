"""Orchestra 原生后端入口；宿主通过参数注入连接和服务端工具适配器。"""
from .agy_bridge import AgyBridgeSession
from .bridge import ClaudeBridgeSession
from .codex_bridge import CodexBridgeSession
from .plugin import API_VERSION, create_session, describe

PROTOCOL_VERSION = API_VERSION


def session_for(target, **host):
    channel = getattr(target, "channel", None)
    provider = {"claude-official": "claude", "codex-official": "codex"}.get(channel)
    if provider is None:
        raise ValueError("该 Orchestra 目标不属于 CliWeave 原生桥；SeatMux 自动账号池继续由其原所有者管理")
    return create_session(provider, target, **host)


__all__ = ["PROTOCOL_VERSION", "AgyBridgeSession", "ClaudeBridgeSession", "CodexBridgeSession", "describe", "session_for"]
