"""仅管理密钥可用的本机控制面；不接收供应商 token 或任意命令。"""
from __future__ import annotations

import asyncio
import json
import tempfile
from dataclasses import replace

from fastapi import Request

from . import native
from .accounts import PROVIDERS


def account_session(account, cwd, model=None):
    session = native.prepare_session(PROVIDERS[account.provider], cwd, model)
    return replace(session, environment={**session.environment, **account.environment})


async def account_status(account):
    if account.provider == "agy":
        # agy 没有只读登录状态命令；不以安装成功或模型目录冒充认证。
        import shutil
        return {"status": "unknown", "installed": shutil.which("agy") is not None,
                "authentication_verified": False, "generation_verified": False,
                "message": "请在原生 agy 内确认登录；ACP authenticate 可能交互，不在只读检查中触发"}
    with tempfile.TemporaryDirectory(prefix="cliweave-check-") as cwd:
        session = account_session(account, cwd)
        if account.provider == "claude":
            status, _ = await asyncio.to_thread(native.session_status, session)
            return status
        from .codex_auth import CodexRPC, _public_status
        rpc = CodexRPC(session)
        try:
            await rpc.connect()
            return _public_status(await rpc.request("account/read", {"refreshToken": False}))
        finally:
            await rpc.close()


async def native_models(account):
    if account.provider == "claude":
        return {"data": [{"id": name} for name in ("opus", "sonnet", "haiku", "fable")],
                "source": "documented_native_aliases", "generation_verified": False}
    if account.provider == "codex":
        from .codex_auth import CodexRPC
        with tempfile.TemporaryDirectory(prefix="cliweave-models-") as cwd:
            rpc = CodexRPC(account_session(account, cwd))
            try:
                await rpc.connect()
                result = await rpc.request("model/list", {})
                return {"data": [{"id": row["id"], "default": row.get("isDefault") is True} for row in result.get("data", [])],
                        "source": "native_model_list", "generation_verified": False}
            finally:
                await rpc.close()
    import os
    from types import SimpleNamespace

    from .agy_bridge import agy_command
    from .rpc_bridge import RPCBridgeSession

    class Catalog(RPCBridgeSession):
        async def native_event(self, row):
            if "id" in row:
                await self.write_rpc({"jsonrpc": "2.0", "id": row["id"], "error": {"code": -32601, "message": "Catalog does not execute tools"}})

    rpc = Catalog(SimpleNamespace(model="", account=account), timeout=20)
    try:
        rpc.setup({"messages": []})
        await rpc.launch(agy_command(account), dict(os.environ))
        init = await rpc.request("initialize", {"protocolVersion": 1, "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}})
        if "oauth-personal" not in {a.get("id") for a in init.get("authMethods", [])}:
            raise ValueError("agy 未声明原生 personal OAuth")
        await rpc.request("authenticate", {"methodId": "oauth-personal"})
        result = await rpc.request("session/new", {"cwd": rpc._tmp.name, "mcpServers": []})
        models = result.get("models", {})
        return {"data": [{"id": row["modelId"], "default": row["modelId"] == models.get("currentModelId")}
                         for row in models.get("availableModels", [])], "source": "native_acp_catalog", "generation_verified": False}
    finally:
        await rpc.close()


def install_management(app, store, error):
    check_lock = asyncio.Semaphore(1)

    @app.get("/", include_in_schema=False)
    async def console():
        from pathlib import Path

        from fastapi.responses import HTMLResponse
        return HTMLResponse(Path(__file__).with_name("web").joinpath("console.html").read_text(encoding="utf-8"), headers={
            "cache-control": "no-store", "x-content-type-options": "nosniff", "referrer-policy": "no-referrer",
            "content-security-policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"})

    async def body(request):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 65536:
                raise error(413, "request_too_large", "管理请求超过64KiB")
            raw.extend(chunk)
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise TypeError("管理请求须为对象")
            return value
        except (ValueError, TypeError) as exc:
            raise error(400, "invalid_request_error", "管理请求须为 JSON 对象") from exc

    def mutate(function, *args):
        try:
            return function(*args)
        except (ValueError, TypeError) as exc:
            raise error(400, "invalid_request_error", str(exc)) from exc

    @app.get("/v0/management/accounts")
    async def accounts():
        return {"data": store.accounts()}

    @app.post("/v0/management/accounts")
    async def add(request: Request):
        row = await body(request)
        if set(row) - {"id", "provider", "directory"}:
            raise error(400, "invalid_request_error", "账号登记只接受 id、provider、directory；不接收凭据")
        account = mutate(store.add_account, row.get("id"), row.get("provider"), row.get("directory"))
        return {"id": account.id, "authentication": "unknown", "generation_verified": False}

    @app.patch("/v0/management/accounts/{account_id}")
    async def enable(account_id: str, request: Request):
        row = await body(request)
        if set(row) != {"enabled"}:
            raise error(400, "invalid_request_error", "仅支持 enabled 更新")
        mutate(store.enable, account_id, row["enabled"])
        return {"id": account_id, "enabled": row["enabled"]}

    @app.delete("/v0/management/accounts/{account_id}")
    async def remove(account_id: str):
        mutate(store.remove, account_id)
        return {"removed": True, "native_credentials_deleted": False}

    @app.post("/v0/management/accounts/{account_id}/check")
    async def check(account_id: str):
        account = mutate(store.account, account_id)
        async with check_lock:
            try:
                async with asyncio.timeout(30):
                    return await account_status(account)
            except (ValueError, OSError, TimeoutError):
                raise error(502, "native_check_failed", "原生认证检查失败；没有启动生成或自动换账号")

    @app.get("/v0/management/accounts/{account_id}/models")
    async def discover(account_id: str):
        account = mutate(store.account, account_id)
        async with check_lock:
            try:
                async with asyncio.timeout(30):
                    return await native_models(account)
            except (ValueError, KeyError, OSError, TimeoutError):
                raise error(502, "native_catalog_failed", "无法读取原生模型目录；检查客户端登录和版本，不会提交推理")

    @app.get("/v0/management/routes")
    async def routes():
        return {"data": store.routes()}

    @app.post("/v0/management/routes")
    async def route(request: Request):
        row = await body(request)
        if set(row) - {"alias", "account_id", "model", "enabled"}:
            raise error(400, "invalid_request_error", "模型路由包含未知字段")
        mutate(store.route, row.get("alias"), row.get("account_id"), row.get("model"), row.get("enabled", True))
        return {"configured": True}

    @app.delete("/v0/management/routes/{alias:path}")
    async def unroute(alias: str, account_id: str):
        mutate(store.unroute, alias, account_id)
        return {"removed": True}

    @app.get("/v0/management/usage")
    async def usage():
        return {"data": store.statistics(), "stores_prompts": False, "stores_credentials": False,
                "unknown_tokens_counted_as": "not_reported"}

    @app.get("/v0/management/capabilities")
    async def capabilities():
        return {"backends": ["claude", "codex", "agy"], "protocols": ["messages", "responses", "chat.completions"],
                "client_tools": True, "custom_tools": "Responses 通过 input 字符串中继，不执行 grammar 校验",
                "multimodal": False, "previous_response_id": False, "websocket": False,
                "account_failover_after_start": False, "credentials": "native_client_owned",
                "max_tokens": {"claude": "native_cli_setting", "codex": "instruction_hint", "agy": "instruction_hint"},
                "agy_frontend": False, "generation_verified": False}
