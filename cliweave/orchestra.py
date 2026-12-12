"""Orchestra 原生后端入口；宿主通过参数注入连接和服务端工具适配器。"""
from .bridge import ClaudeBridgeSession

PROTOCOL_VERSION = "1"

__all__ = ["ClaudeBridgeSession", "PROTOCOL_VERSION"]
