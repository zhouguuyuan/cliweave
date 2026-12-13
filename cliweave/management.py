"""仅管理密钥可用的本机控制面；不接收供应商 token 或任意命令。"""
from __future__ import annotations

import asyncio
import json
import tempfile

from fastapi import Request

from . import native
from .accounts import PROVIDERS, identifier
from .quotas import prepare_account_session as account_session
from .quotas import query_quota, snapshot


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
            "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"})

    @app.get("/assets/{filename}", include_in_schema=False)
    async def assets(filename: str):
        from pathlib import Path

        from fastapi.responses import FileResponse
        if filename not in {"console.css", "console.js"}:
            raise error(404, "not_found", "资源不存在")
        return FileResponse(Path(__file__).with_name("web") / filename,
                            media_type="text/css" if filename.endswith(".css") else "text/javascript",
                            headers={"cache-control": "no-cache", "x-content-type-options": "nosniff"})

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
        if set(row) - {"id", "provider", "directory", "isolated"}:
            raise error(400, "invalid_request_error", "账号登记只接受 id、provider、directory、isolated；不接收凭据")
        if type(row.get("isolated", False)) is not bool or row.get("isolated") and row.get("directory"):
            raise error(400, "invalid_request_error", "隔离账号与已有目录不能同时指定")
        directory = row.get("directory")
        created = None
        if row.get("isolated"):
            mutate(identifier, row.get("id"))
            if row.get("provider") not in PROVIDERS:
                raise error(400, "invalid_request_error", "未知原生客户端")
            created = store.home / "profiles" / row["id"]
            try:
                created.mkdir(parents=True, mode=0o700, exist_ok=False)
            except OSError as exc:
                raise error(409, "profile_exists", "隔离目录已存在或无法创建；不会覆盖") from exc
            directory = str(created)
        try:
            account = mutate(store.add_account, row.get("id"), row.get("provider"), directory)
        except BaseException:
            if created:
                created.rmdir()
            raise
        return {"id": account.id, "authentication": "unknown", "generation_verified": False}

    @app.patch("/v0/management/accounts/{account_id}")
    async def enable(account_id: str, request: Request):
        row = await body(request)
        mutate(store.configure_account, account_id, row)
        return {"id": account_id, "updated": True, **row}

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
                    result = await account_status(account)
                    store.save_auth(account_id, result)
                    return result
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

    @app.post("/v0/management/accounts/bulk")
    async def bulk(request: Request):
        row = await body(request)
        if set(row) != {"ids", "action"}:
            raise error(400, "invalid_request_error", "批量操作需要 ids 和 action")
        return mutate(store.bulk, row["ids"], row["action"])

    @app.post("/v0/management/accounts/{account_id}/quota")
    async def quota(account_id: str):
        account = mutate(store.account, account_id)
        try:
            async with asyncio.timeout(30), check_lock:
                value = await query_quota(account)
        except (ValueError, OSError, TimeoutError) as exc:
            code = getattr(exc, "code", "native_quota_unavailable")
            value = snapshot("native", status="error", error=code,
                             message="原生客户端拒绝了当前账号的地区/资格检查；未绕过该限制" if code == "native_eligibility_denied"
                             else "原生额度查询失败；未提交推理、读取凭据或切换账号")
        return store.save_quota(account_id, value)

    @app.get("/v0/management/overview")
    async def overview():
        from . import __version__
        accounts = store.accounts()
        records = store.statistics()
        return {"version": __version__, "accounts": len(accounts), "enabled_accounts": sum(a["enabled"] for a in accounts),
                "active_sessions": len(app.state.sessions), "models": len(store.models()),
                "completed_rounds": sum(r["count"] for r in records if r["outcome"] == "success"),
                "failed_rounds": sum(r["count"] for r in records if r["outcome"] not in {"success", "tool_use"}),
                "usage_known_rounds": sum(r["known_usage_count"] for r in records),
                "input_tokens": sum(r["input_tokens"] for r in records), "output_tokens": sum(r["output_tokens"] for r in records),
                "provider_quota_reset_supported": False}

    @app.get("/v0/management/system")
    async def system():
        """部署视图：版本、监听、数据目录、服务管理器与可复制命令；不含密钥或原生凭据路径。"""
        import os

        from . import deploy
        host, port = getattr(app.state, "listen", ("127.0.0.1", deploy.DEFAULT_PORT))
        instance = os.environ.get("CLIWEAVE_INSTANCE", "default")
        state = await asyncio.to_thread(deploy.service_state, instance, port, store.home)
        state.pop("unit_path", None)
        mode = "systemd-user" if state["under_systemd"] else "foreground"
        return {**state, "listen": f"{host}:{port}", "mode": mode,
                "pid": os.getpid(), "commands": deploy.commands(instance, port, store.home)}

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
                "client_tools": True, "custom_tools": "Responses 仅支持纯文本 input；grammar 请求在启动前拒绝",
                "native_sampling_controls": False, "strict_tool_generation": False,
                "custom_grammar": False, "async_tool_results": False, "merged_readonly_question": True,
                "multimodal": False, "previous_response_id": True, "response_history_storage": "bounded_memory_visible_only", "websocket": False,
                "supports_websocket": False, "supports_multimodal": False, "independent_deployment": True,
                "plugins": ["orchestra.native_backends", "cliweave.model_backends"], "plugin_api_version": "1",
                "features": ["账号批量管理", "原生额度观测与重置时间", "仅本地状态重置", "SSE 增量与缓存用量保真", "只读侧问隔离"],
                "provider_quota_reset_supported": False,
                "quota_sources": {"codex": "account/rateLimits/read", "claude": "native rate_limit_event", "agy": "native usage (default profile only)"},
                "account_failover_after_start": False, "credentials": "native_client_owned",
                "max_tokens": {"claude": "native_cli_setting", "codex": "instruction_hint", "agy": "instruction_hint"},
                "agy_frontend": False, "generation_verified": False}
