"""Read-only loopback integration with the local GPT login machine; credentials never cross CliWeave HTTP."""
from __future__ import annotations

import json
import os
from urllib.parse import urlsplit


def login_machine_url():
    raw = os.environ.get("CLIWEAVE_LOGIN_MACHINE_URL", "http://127.0.0.1:18765").rstrip("/")
    parsed = urlsplit(raw)
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path not in {"", "/"}):
        raise ValueError("Login machine URL must be a loopback HTTP origin without credentials or a path")
    host = "[::1]" if parsed.hostname == "::1" else "127.0.0.1"
    return f"http://{host}:{parsed.port or 80}"


async def login_machine_status():
    import httpx
    base = login_machine_url()
    url = base + "/"
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=3.0) as client:
            async with client.stream("GET", base + "/api/status", headers={"Accept-Encoding": "identity"}) as response:
                response.raise_for_status()
                payload = bytearray()
                async for block in response.aiter_raw():
                    if len(payload) + len(block) > 1024 * 1024:
                        return {"available": False, "url": url, "error": "login_machine_response_too_large"}
                    payload.extend(block)
                data = json.loads(payload)
    except Exception:
        return {"available": False, "url": url, "error": "login_machine_unreachable"}
    if not isinstance(data, dict):
        return {"available": False, "url": url, "error": "invalid_login_machine_response"}
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    safe_counts = {key: value for key, value in counts.items()
                   if key in {"ok", "failed", "pending", "running", "total", "skipped"}
                   and type(value) is int and value >= 0}
    return {"available": True, "url": url, "running": bool(data.get("running")),
            "counts": safe_counts, "credentials_proxied": False}
