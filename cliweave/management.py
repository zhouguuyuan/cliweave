"""Local control plane accessible only with a management key; accepts neither provider tokens nor arbitrary commands."""
from __future__ import annotations

import asyncio
import json
import tempfile

from fastapi import Request

from . import native
from .nodes import node_environment, subscription
from .accounts import PROVIDERS, identifier
from .quotas import prepare_account_session as account_session
from .quotas import query_quota, snapshot


async def account_status(account):
    if account.provider == "agy":
        # agy has no read-only sign-in status command; installation or a model catalog does not prove authentication.
        import shutil
        return {"status": "unknown", "installed": shutil.which("agy") is not None,
                "authentication_verified": False, "generation_verified": False,
                "message": "Confirm sign-in in native agy; ACP authenticate can be interactive and is not triggered by read-only checks"}
    with tempfile.TemporaryDirectory(prefix="cliweave-check-") as cwd:
        session = account_session(account, cwd)
        if account.provider == "claude":
            async with node_environment(account) as proxy:
                session.environment.update(proxy)
                status, _ = await asyncio.to_thread(native.session_status, session)
                return status
        from .codex_auth import CodexRPC, _public_status
        rpc = CodexRPC(session, account)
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
            rpc = CodexRPC(account_session(account, cwd), account)
            try:
                await rpc.connect()
                models, seen = {}, set()
                cursor = None
                async with asyncio.timeout(30):
                    while True:
                        result = await rpc.request("model/list", {"cursor": cursor} if cursor else {})
                        if not isinstance(result.get("data"), list):
                            raise ValueError("Invalid Codex model/list page")
                        for row in result["data"]:
                            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
                                raise ValueError("Invalid Codex model identifier")
                            models[row["id"]] = row.get("isDefault") is True
                        cursor = result.get("nextCursor")
                        if cursor is None:
                            break
                        if not isinstance(cursor, str) or not cursor or cursor in seen:
                            raise ValueError("Invalid or repeated Codex model/list cursor")
                        seen.add(cursor)
                return {"data": [{"id": name, "default": default} for name, default in models.items()],
                        "source": "native_model_list", "generation_verified": False}
            finally:
                await rpc.close()
    import os
    from types import SimpleNamespace

    from .agy_bridge import acp_models, agy_command
    from .rpc_bridge import RPCBridgeSession

    class Catalog(RPCBridgeSession):
        async def native_event(self, row):
            if "id" in row:
                await self.write_rpc({"jsonrpc": "2.0", "id": row["id"], "error": {"code": -32601, "message": "Catalog does not execute tools"}})

    rpc = Catalog(SimpleNamespace(model="", account=account), timeout=20)
    try:
        rpc.setup({"messages": []})
        await rpc.launch(agy_command(account), {**os.environ, **account.environment})
        init = await rpc.request("initialize", {"protocolVersion": 1, "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}})
        if init.get("protocolVersion") != 1 or "oauth-personal" not in {a.get("id") for a in init.get("authMethods", [])}:
            raise ValueError("agy did not declare ACP v1 and native personal OAuth")
        await rpc.request("authenticate", {"methodId": "oauth-personal"})
        result = await rpc.request("session/new", {"cwd": rpc._tmp.name, "mcpServers": []})
        return {"data": acp_models(result), "source": "native_acp_catalog", "generation_verified": False}
    finally:
        await rpc.close()


def install_management(app, store, error):
    from importlib.metadata import PackageNotFoundError, distribution
    from pathlib import Path

    from fastapi.responses import JSONResponse
    from .codex_auth import CodexAuth
    from .official_auth import AuthFlowError

    try:
        plugins = sorted({ep.group for ep in distribution('cliweave').entry_points if ep.group.endswith('_backends')})
    except PackageNotFoundError:
        plugins = []  # An uninstalled source tree has no entry point for host discovery.
    check_lock = asyncio.Semaphore(1)
    signin = CodexAuth()
    app.state.codex_signin = signin
    owner = None
    signin_deployments = {}

    def signin_policy(account_id, session_id):
        if session_id not in signin_deployments:
            from . import market
            plugin = market.capability(store, 'account-policy')
            if not plugin:
                result = {'status': 'plugin_disabled', 'deployed': False,
                          'reason': 'No account-policy plugin is enabled'}
            else:
                try:
                    deployed = market.deploy(store, plugin['id'], account_id, list(market.POLICY_FEATURES))
                    result = {'status': 'deployed', 'deployed': True,
                              'plugin_id': deployed['plugin_id'], 'features': deployed['features']}
                except Exception as exc:
                    result = {'status': 'failed', 'deployed': False, 'error': type(exc).__name__}
            signin_deployments[session_id] = result
        return signin_deployments[session_id]

    def managed_profile(provider, account_id, directory):
        expected = store.home / 'profiles' / account_id
        return (provider == 'codex' and directory is not None and Path(directory) == expected
                and expected.resolve() == expected and expected.is_dir())

    def pending():
        return signin.lock.locked() or any(s.phase == 'waiting' for s in signin.sessions.values())

    def require_idle(ids):
        if owner in ids and pending():
            raise error(409, 'login_pending', 'Finish or cancel sign-in before changing this account.')

    @app.post('/v0/management/accounts/{account_id}/login')
    async def start_signin(account_id: str, request: Request):
        nonlocal owner
        if await body(request):
            raise error(400, 'invalid_request_error', 'Send an empty JSON object. Credentials are not accepted.')
        account = mutate(store.account, account_id)
        if not managed_profile(account.provider, account.id, account.directory):
            raise error(409, 'profile_required', 'Create a separate Codex profile. Default and external directories cannot be changed here.')
        if any(r['account_id'] == account_id for r in store.routes()):
            raise error(409, 'profile_in_use', 'This profile already has routes. Add a separate profile instead.')
        if pending():
            raise error(409, 'login_pending', 'Another sign-in is active. Finish or cancel it first.')
        owner = account_id
        signin_deployments.clear()
        try:
            row = await signin.start(account=account)
        except AuthFlowError as exc:
            raise error(exc.status, 'login_failed', str(exc)) from exc
        return JSONResponse({'id': row['id'], 'authorization_url': row['authorization_url']},
                            headers={'Cache-Control': 'no-store'})

    @app.get('/v0/management/accounts/{account_id}/login/{session_id}')
    @app.delete('/v0/management/accounts/{account_id}/login/{session_id}')
    async def signin_status(account_id: str, session_id: str, request: Request):
        if account_id != owner or signin.lock.locked():
            raise error(404, 'login_not_found', 'No matching sign-in session.')
        try:
            row = await signin.cancel(session_id) if request.method == 'DELETE' else signin.get(session_id)
        except AuthFlowError as exc:
            raise error(exc.status, 'login_not_found', str(exc)) from exc
        payload = {'phase': row['phase'], 'error': row['error']}
        if row['phase'] == 'authenticated':
            payload['policy_deployment'] = signin_policy(account_id, session_id)
        return JSONResponse(payload, headers={'Cache-Control': 'no-store'})

    @app.get("/", include_in_schema=False)
    async def console():
        from fastapi.responses import HTMLResponse
        return HTMLResponse(Path(__file__).with_name("web").joinpath("console.html").read_text(encoding="utf-8"), headers={
            "cache-control": "no-store", "x-content-type-options": "nosniff", "referrer-policy": "no-referrer",
            "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"})

    @app.get("/assets/{filename}", include_in_schema=False)
    async def assets(filename: str):
        from pathlib import Path

        from fastapi.responses import FileResponse
        if filename not in {"console.css", "console.js"}:
            raise error(404, "not_found", "Resource not found")
        return FileResponse(Path(__file__).with_name("web") / filename,
                            media_type="text/css" if filename.endswith(".css") else "text/javascript",
                            headers={"cache-control": "no-cache", "x-content-type-options": "nosniff"})

    async def body(request):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 65536:
                raise error(413, "request_too_large", "Management request exceeds 64 KiB")
            raw.extend(chunk)
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise TypeError("Management request must be an object")
            return value
        except (ValueError, TypeError, RecursionError) as exc:
            raise error(400, "invalid_request_error", "Management request must be a JSON object") from exc

    def mutate(function, *args):
        try:
            return function(*args)
        except (ValueError, TypeError) as exc:
            raise error(400, "invalid_request_error", str(exc)) from exc

    import_lock = asyncio.Lock()

    def require_network():
        if not market.capability(store, "network"):
            raise error(409, "plugin_required",
                        "Install and enable an egress-node plugin before using account proxy nodes")

    @app.get("/v0/management/nodes")
    async def nodes():
        require_network()
        return {"data": store.nodes()}

    @app.post("/v0/management/nodes")
    async def import_nodes(request: Request):
        require_network()
        row = await body(request)
        if set(row) != {"url"}:
            raise error(400, "invalid_request_error", "Supply only the HTTPS subscription URL")
        if import_lock.locked():
            raise error(409, "import_pending", "A subscription import is already running")
        async with import_lock:
            try:
                entries = await asyncio.to_thread(subscription, row["url"])
            except ValueError as exc:
                raise error(400, "invalid_subscription", str(exc)) from exc
            return {"data": mutate(store.import_nodes, entries)}

    @app.delete("/v0/management/nodes/{node_id}")
    async def remove_node(node_id: str):
        require_network()
        mutate(store.remove_node, node_id)
        return {"removed": True}

    @app.get("/v0/management/accounts")
    async def accounts():
        data = store.accounts()
        for row in data:
            row['managed_codex'] = managed_profile(row['provider'], row['id'], row['directory'])
            if row['id'] == owner:
                row['pending_login'] = next((s.id for s in signin.sessions.values() if s.phase == 'waiting'), None)
        return {"data": data}

    @app.post("/v0/management/accounts")
    async def add(request: Request):
        row = await body(request)
        if set(row) - {"id", "provider", "directory", "isolated", "node_id", "egress_mode"}:
            raise error(400, "invalid_request_error", "Account registration accepts only id, provider, directory, isolated, node_id, and egress_mode; credentials are not accepted")
        if row.get("egress_mode") is not None:
            if row["egress_mode"] not in {"sticky", "random"}:
                raise error(400, "invalid_request_error", "egress_mode must be sticky or random")
            if row["egress_mode"] == "random":
                require_network()
        if type(row.get("isolated", False)) is not bool or row.get("isolated") and row.get("directory"):
            raise error(400, "invalid_request_error", "An isolated account and an existing directory cannot both be specified")
        if row.get("node_id") is not None:
            require_network()
        directory = row.get("directory")
        created = None
        if row.get("isolated"):
            mutate(identifier, row.get("id"))
            if row.get("provider") not in PROVIDERS:
                raise error(400, "invalid_request_error", "Unknown native client")
            created = store.home / "profiles" / row["id"]
            try:
                created.mkdir(parents=True, mode=0o700, exist_ok=False)
            except OSError as exc:
                raise error(409, "profile_exists", "Isolated directory already exists or cannot be created; it will not be overwritten") from exc
            directory = str(created)
        try:
            account = mutate(store.add_account, row.get("id"), row.get("provider"), directory,
                             row.get("node_id"), row.get("egress_mode"))
        except BaseException:
            if created:
                created.rmdir()
            raise
        return {"id": account.id, "authentication": "unknown", "generation_verified": False}

    @app.patch("/v0/management/accounts/{account_id}")
    async def enable(account_id: str, request: Request):
        row = await body(request)
        if "node_id" in row:
            require_idle([account_id])
            if row["node_id"] is not None:
                require_network()
        if row.get("egress_mode") == "random":
            require_network()
        mutate(store.configure_account, account_id, row)
        return {"id": account_id, "updated": True, **row}

    @app.delete("/v0/management/accounts/{account_id}")
    async def remove(account_id: str):
        require_idle([account_id])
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
                raise error(502, "native_check_failed", "Native authentication check failed; no generation started or automatic account switch occurred")

    @app.get("/v0/management/accounts/{account_id}/models")
    async def discover(account_id: str):
        account = mutate(store.account, account_id)
        async with check_lock:
            try:
                async with asyncio.timeout(30):
                    return await native_models(account)
            except (ValueError, KeyError, OSError, TimeoutError):
                raise error(502, "native_catalog_failed", "Cannot read the native model catalog; check client sign-in and version. No inference is submitted")

    @app.post("/v0/management/accounts/bulk")
    async def bulk(request: Request):
        row = await body(request)
        if set(row) != {"ids", "action"}:
            raise error(400, "invalid_request_error", "Bulk operations require ids and action")
        if row['action'] == 'remove' and isinstance(row['ids'], list):
            require_idle(row['ids'])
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
                             message="Native client rejected the region/eligibility check for this account; the restriction was not bypassed" if code == "native_eligibility_denied"
                             else "Native quota query failed; no inference submitted, credentials read, or account switch performed")
        return store.save_quota(account_id, value)

    @app.post("/v0/management/accounts/{account_id}/reset-quota")
    async def reset_quota(account_id: str, request: Request):
        if await body(request):
            raise error(400, "invalid_request_error",
                        "Send an empty JSON object. Official reset consumption accepts no custom parameters.")
        account = mutate(store.account, account_id)
        from . import provider_reset
        try:
            async with asyncio.timeout(45):
                result = await provider_reset.consume_reset(account, store=store)
        except provider_reset.ProviderResetError as exc:
            if exc.code == "reset_busy":
                raise error(409, "reset_busy", str(exc)) from exc
            if exc.code == "unsupported_provider":
                raise error(400, "unsupported_provider", str(exc)) from exc
            raise error(502, "native_reset_failed",
                        "Official provider reset failed; no credential was logged. Check native sign-in and client version.") from exc
        except (ValueError, OSError, TimeoutError):
            raise error(502, "native_reset_failed",
                        "Official provider reset failed; no credential was logged. Check native sign-in and client version.")
        outcome = result.get("outcome")
        response = {"account_id": account_id, "outcome": outcome, "provider_quota_reset_attempted": result["attempted"]}
        if outcome == "reset":
            try:
                async with asyncio.timeout(30):
                    refreshed = await query_quota(account)
                if not isinstance(refreshed, dict):
                    raise ValueError("Quota refresh returned no snapshot")
                store.save_quota(account_id, refreshed)
                response["quota_refresh"] = "updated"
            except (ValueError, OSError, TimeoutError):
                response["quota_refresh"] = "failed"
        return response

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
                "provider_quota_reset_supported": True}

    @app.get("/v0/management/system")
    async def system():
        """Deployment view: version, listener, data directory, service manager, and copyable commands; excludes keys and native credential paths."""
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
            raise error(400, "invalid_request_error", "Model route contains unknown fields")
        require_idle([row.get('account_id')])
        mutate(store.route, row.get("alias"), row.get("account_id"), row.get("model"), row.get("enabled", True))
        return {"configured": True}

    @app.delete("/v0/management/routes/{alias:path}")
    async def unroute(alias: str, account_id: str):
        mutate(store.unroute, alias, account_id)
        return {"removed": True}

    from . import market

    @app.get('/v0/management/plugins')
    def plugin_list():
        return {'data': mutate(market.listing, store)}

    @app.post('/v0/management/plugins')
    async def plugin_install(request: Request):
        return mutate(market.install, store, await body(request))

    @app.patch('/v0/management/plugins/{plugin_id}')
    async def plugin_configure(plugin_id: str, request: Request):
        row = await body(request)
        if set(row) != {'enabled', 'version'} or not isinstance(row['version'], str):
            raise error(400, 'invalid_request_error', 'Specify enabled and the installed version')
        return mutate(market.configure, store, plugin_id, row['enabled'], row['version'])

    @app.delete('/v0/management/plugins/{plugin_id}')
    def plugin_remove(plugin_id: str):
        return mutate(market.uninstall, store, plugin_id)

    @app.post('/v0/management/plugins/{plugin_id}/run')
    async def plugin_run(plugin_id: str):
        from . import onboarding, policies
        with store.db() as db:
            installed = db.execute('SELECT manifest FROM plugins WHERE id=?', (plugin_id,)).fetchone()
        if not installed:
            raise error(400, 'invalid_request_error', 'Plugin is not installed')
        item = json.loads(installed['manifest'])
        hook = item['hook']
        if hook == 'usage':
            return mutate(market.report, store, plugin_id)
        if hook == 'account-policy':
            try:
                return await policies.run_policy(store, plugin_id)
            except ValueError as exc:
                raise error(400, 'invalid_request_error', str(exc)) from exc
        if hook in {'network', 'onboarding'}:
            active = market.capability(store, hook)
            if not active or active['id'] != plugin_id:
                raise error(400, 'invalid_request_error', 'Enable this capability plugin before running it')
            if hook == 'onboarding':
                try:
                    return await onboarding.login_machine_status()
                except ValueError as exc:
                    raise error(400, 'invalid_request_error', str(exc)) from exc
            return {'hook': 'network', 'nodes': len(mutate(store.nodes))}
        raise error(400, 'invalid_request_error', 'This plugin has no runnable action')

    @app.get('/v0/management/plugins/{plugin_id}/report')
    def plugin_last_report(plugin_id: str):
        from . import policies
        with store.db() as db:
            row = db.execute('SELECT hook FROM plugins WHERE id=?', (plugin_id,)).fetchone()
        if not row:
            raise error(400, 'invalid_request_error', 'Plugin is not installed')
        if row['hook'] != 'account-policy':
            raise error(400, 'invalid_request_error', 'This plugin does not produce policy reports')
        report = mutate(policies.last_report, store, plugin_id)
        return {'plugin_id': plugin_id, 'ran': report is not None, 'report': report}

    @app.get('/v0/management/onboarding/status')
    async def onboarding_status():
        from . import onboarding
        if not market.capability(store, 'onboarding'):
            raise error(409, 'plugin_required',
                        'Install and enable a login-machine plugin before reading onboarding status')
        try:
            return await onboarding.login_machine_status()
        except ValueError as exc:
            raise error(400, 'invalid_request_error', str(exc)) from exc

    @app.get('/v0/management/plugins/{plugin_id}/deployments')
    def plugin_deployments(plugin_id: str):
        return mutate(market.deployments, store, plugin_id)

    @app.post('/v0/management/plugins/{plugin_id}/deployments')
    async def plugin_deploy(plugin_id: str, request: Request):
        row = await body(request)
        if set(row) != {'account_id', 'features'}:
            raise error(400, 'invalid_request_error', 'Specify account_id and features')
        return mutate(market.deploy, store, plugin_id, row['account_id'], row['features'])

    @app.delete('/v0/management/plugins/{plugin_id}/deployments/{account_id}')
    def plugin_undeploy(plugin_id: str, account_id: str):
        return mutate(market.undeploy, store, plugin_id, account_id)

    @app.get("/v0/management/usage")
    async def usage():
        return {"data": store.statistics(), "stores_prompts": False, "stores_credentials": False,
                "codex_turns": app.state.codex_turns, "codex_rate_limits": store.codex_rate_limits(),
                "unknown_tokens_counted_as": "not_reported"}

    @app.get("/v0/management/capabilities")
    async def capabilities():
        return {"backends": ["claude", "codex", "agy"], "protocols": ["messages", "responses", "chat.completions"],
                "managed_sign_in": {"codex": "official_browser"},
                "client_tools": True, "custom_tools": "Responses supports plain-text input only; grammar requests are rejected before startup",
                "native_sampling_controls": False, "strict_tool_generation": False,
                "custom_grammar": False, "async_tool_results": False, "merged_readonly_question": True,
                "multimodal": False, "previous_response_id": True, "response_history_storage": "bounded_memory_visible_only", "websocket": False,
                "supports_websocket": False, "supports_multimodal": False, "independent_deployment": True,
                "plugins": plugins, "plugin_api_version": "1",
                "plugin_hooks": list(market.FIELDS) + list(market.CAPABILITIES),
                "features": ["Bulk account management", "Native quota observations and reset times", "Local-only state reset", "Official Codex quota reset redemption", "Faithful SSE deltas and cache usage", "Read-only side-question isolation"],
                "provider_quota_reset_supported": True,
                "provider_quota_reset_providers": ["codex"],
                "quota_sources": {"codex": "account/rateLimits/read", "claude": "native rate_limit_event", "agy": "native usage (default profile only)"},
                "account_failover_after_start": False, "credentials": "native_client_owned",
                "max_tokens": {"claude": "native_cli_setting", "codex": "instruction_hint", "agy": "instruction_hint"},
                "agy_frontend": False, "generation_verified": False}
