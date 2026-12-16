"""Orchestra native backend entry point; the host injects connection and server tool adapters through arguments."""
from .agy_bridge import AgyBridgeSession
from .bridge import ClaudeBridgeSession
from .codex_bridge import CodexBridgeSession
from .plugin import API_VERSION, create_session, describe

PROTOCOL_VERSION = API_VERSION


def session_for(target, **host):
    channel = getattr(target, "channel", None)
    provider = {"claude-official": "claude", "codex-official": "codex"}.get(channel)
    if provider is None:
        raise ValueError("This Orchestra target is not a CliWeave native bridge target; SeatMux automatic account pools remain managed by their original owner")
    return create_session(provider, target, **host)


__all__ = ["PROTOCOL_VERSION", "AgyBridgeSession", "ClaudeBridgeSession", "CodexBridgeSession", "describe", "session_for"]
