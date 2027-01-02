"""Account and frontend entry points; hand sign-in to native clients without collecting credentials over HTTP."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from .accounts import PROVIDERS, Store, identifier


def add_commands(commands):
    account = commands.add_parser("account", help="Manage native account directory registrations without importing subscription tokens")
    account.add_argument("--home", help="Private CliWeave state directory")
    actions = account.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    add = actions.add_parser("add")
    add.add_argument("id")
    add.add_argument("--provider", choices=tuple(PROVIDERS), required=True)
    add.add_argument("--egress-mode", choices=("sticky", "random"),
                     help="Use one bound node or rotate over the imported node pool per new session")
    locations = add.add_mutually_exclusive_group()
    locations.add_argument("--directory", help="Absolute path to an existing native configuration directory")
    locations.add_argument("--isolated", action="store_true", help="Create an empty isolated native directory, then sign in separately")
    for action in ("login", "check", "remove", "enable", "disable", "models", "quota", "reset-quota", "reset-state", "reset-usage"):
        sub = actions.add_parser(action)
        sub.add_argument("id")
        if action == "models":
            sub.add_argument("--register", action="store_true", help="Register native catalog models with provider/model aliases")
    egress = actions.add_parser("egress")
    egress.add_argument("id")
    egress.add_argument("mode", choices=("sticky", "random"))
    route = commands.add_parser("route", help="Manage aliases for native accounts and models")
    route.add_argument("--home")
    actions = route.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    set_route = actions.add_parser("set")
    set_route.add_argument("alias")
    set_route.add_argument("--account", required=True)
    set_route.add_argument("--model", required=True)
    remove = actions.add_parser("remove")
    remove.add_argument("alias")
    remove.add_argument("--account", required=True)
    front = commands.add_parser("front", help="Connect the Claude Code/Codex/Pi frontend to local CliWeave for this invocation, preserving shared configuration",
                                epilog="Example: cliweave front --client pi --model claude-official --print --prompt 'Reply only OK'")
    front.add_argument("--client", choices=("claude", "codex", "pi"), required=True)
    front.add_argument("--model", required=True, help="Registered route alias")
    front.add_argument("--url", default="http://127.0.0.1:47321")
    front.add_argument("--home")
    front.add_argument("--cwd", default=str(Path.cwd()))
    front.add_argument("--print", dest="print_mode", action="store_true", help="Print a single turn from the native frontend")
    front.add_argument("--prompt")
    front.add_argument("--session-id", type=UUID, help="Pi only: continue or create this session UUID in --cwd")
    front.add_argument("--cache-prefix", action="store_true",
                       help="Codex only: persist an empty native template including tool descriptions and schemas for independent starts")
    front.add_argument("--reuse-thread", action="store_true",
                       help="Allow matching Codex backend turns to retain an idle native thread for up to 600 seconds (automatic with a Claude Code session ID)")


def _pi_extension(url, alias, reuse_thread, targets):
    # Pi reads provider settings from extensions; this file holds no key (Pi resolves the env var name) and is removed on exit.
    # Pi's Messages provider sends no session header, so expose its session ID in the Claude Code metadata form CliWeave routes on.
    headers = {"x-cliweave-thread-reuse": "1"} if reuse_thread else {}
    inputs = ["text", "image"] if {provider for provider, _ in targets} == {"claude"} else ["text"]
    return f"""export default function (pi) {{
  pi.registerProvider("cliweave", {{ baseUrl: {json.dumps(url)}, api: "anthropic-messages", apiKey: "$CLIWEAVE_CLIENT_KEY",
    headers: {json.dumps(headers)}, models: [{{ id: {json.dumps(alias)}, name: {json.dumps(alias)}, reasoning: false,
    input: {json.dumps(inputs)}, contextWindow: 200000, maxTokens: 32000, cost: {{ input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }} }}] }});
  pi.on("before_provider_request", (event, ctx) => {{
    if (ctx.model?.provider !== "cliweave") return;
    return {{ ...event.payload, metadata: {{ user_id: JSON.stringify({{ session_id: ctx.sessionManager.getSessionId() }}) }} }};
  }});
}}
"""


def _pi_print(command, cwd, env):
    # Pi JSON mode can exit zero after a provider error. Stream JSONL unchanged; judge the final run, not an interim retry.
    reason = None
    settled = False
    valid = True
    with subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE) as process:
        try:
            for line in process.stdout:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    valid = False
                    continue
                if not isinstance(event, dict):
                    valid = False
                    continue
                kind = event.get("type")
                if kind in ("agent_start", "turn_start"):
                    reason, settled = None, False
                elif kind == "message_end":
                    message = event.get("message")
                    if isinstance(message, dict) and message.get("role") == "assistant":
                        reason, settled = message.get("stopReason"), False
                elif kind == "agent_settled":
                    settled = event.get("aborted") is False
        except BaseException:
            process.terminate()
            raise
    if process.returncode:
        return process.returncode
    if not valid or not settled or reason != "stop":
        print("Pi did not finish successfully; check the final assistant message and agent_settled event in stdout", file=sys.stderr)
        return 1
    return 0


def _codex_front_model(targets, alias, executable):
    # 只使用本机客户端随附的同款模型定义，不查询账号或替其他模型猜测能力。
    if len(targets) != 1:
        return None
    (provider, model), = targets
    if provider != "codex":
        return None
    try:
        result = subprocess.run([executable, "debug", "models", "--bundled"], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=10)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Codex bundled model lookup timed out; frontend not started") from exc
    if result.returncode:
        return None  # 旧客户端没有离线目录命令，保留原生请求路径。
    for entry in json.loads(result.stdout)["models"]:
        if entry["slug"] == model and entry.get("tool_mode") in ("code_mode", "code_mode_only"):
            return {**entry, "slug": alias, "display_name": alias, "tool_mode": "direct",
                    "apply_patch_tool_type": None, "supports_search_tool": False}
    return None


def run(args):
    store = Store(args.home)
    if args.command == "account":
        if args.action == "list":
            output = store.accounts()
        elif args.action == "add":
            directory = args.directory
            if args.isolated:
                identifier(args.id)
                path = store.home / "profiles" / args.id
                path.mkdir(parents=True, mode=0o700, exist_ok=False)
                directory = str(path)
            account = store.add_account(args.id, args.provider, directory, egress_mode=args.egress_mode)
            output = {"id": account.id, "provider": account.provider, "authentication": "unknown",
                      "egress_mode": account.egress_mode}
        else:
            account = store.account(args.id)
            if args.action == "remove":
                store.remove(args.id)
                output = {"removed": True, "native_credentials_deleted": False}
            elif args.action in {"enable", "disable"}:
                store.enable(args.id, args.action == "enable")
                output = {"id": args.id, "enabled": args.action == "enable"}
            elif args.action == "check":
                from .management import account_status
                output = asyncio.run(account_status(account))
                store.save_auth(args.id, output)
            elif args.action == "quota":
                from .quotas import query_quota, snapshot
                async def read_quota():
                    async with asyncio.timeout(30):
                        return await query_quota(account)
                try:
                    value = asyncio.run(read_quota())
                except (ValueError, OSError, TimeoutError) as exc:
                    value = snapshot("native", status="error", error=getattr(exc, "code", "native_quota_unavailable"))
                output = store.save_quota(args.id, value)
            elif args.action == "reset-quota":
                from .provider_reset import ProviderResetError, consume_reset
                from .quotas import query_quota
                async def redeem():
                    async with asyncio.timeout(45):
                        result = await consume_reset(account, store=store)
                    if result.get("outcome") == "reset":
                        try:
                            async with asyncio.timeout(30):
                                refreshed = await query_quota(account)
                            store.save_quota(args.id, refreshed)
                        except (ValueError, OSError, TimeoutError):
                            pass
                    return result
                try:
                    result = asyncio.run(redeem())
                except ProviderResetError as exc:
                    raise ValueError(str(exc)) from exc
                except (ValueError, OSError, TimeoutError) as exc:
                    raise ValueError("Official provider reset failed; check native sign-in and client version") from exc
                output = {"account_id": args.id, "outcome": result.get("outcome"),
                          "provider_quota_reset_attempted": result["attempted"]}
            elif args.action in {"reset-state", "reset-usage"}:
                output = store.bulk([args.id], args.action.replace("-", "_"))
            elif args.action == "egress":
                store.configure_account(args.id, {"egress_mode": args.mode})
                output = {"id": args.id, "egress_mode": args.mode}
            elif args.action == "models":
                from .management import native_models
                output = asyncio.run(native_models(account))
                if args.register:
                    for row in output["data"]:
                        store.route(account.provider + "/" + row["id"], account.id, row["id"])
                    output["registered"] = True
            else:
                if account.provider == "agy":
                    from .agy_bridge import agy_command
                    command, env = agy_command(account, login=True), {**os.environ, **account.environment}
                else:
                    from .management import account_session
                    session = account_session(account, str(Path.cwd()))
                    command = session.command(*(["auth", "login", "--claudeai"] if account.provider == "claude" else ["login", "--device-auth"]))
                    env = session.environment
                if account.node_config is not None:
                    from .nodes import node_environment

                    async def login():
                        async with node_environment(account) as proxy:
                            process = await asyncio.create_subprocess_exec(*command, env={**env, **proxy})
                            return await process.wait()
                    return asyncio.run(login())
                os.execvpe(command[0], command, env)
                return 0
    elif args.command == "route":
        if args.action == "list":
            output = store.routes()
        elif args.action == "set":
            store.route(args.alias, args.account, args.model)
            output = {"configured": True}
        else:
            store.unroute(args.alias, args.account)
            output = {"removed": True}
    else:
        parsed = urlsplit(args.url)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
            raise ValueError("--url requires a local HTTP origin without a path or credentials")
        if not Path(args.cwd).is_dir():
            raise ValueError("--cwd must point to an existing project directory")
        executable = shutil.which(args.client)
        if not executable:
            raise ValueError("Selected native frontend not found")
        if args.session_id and args.client != "pi":
            raise ValueError("--session-id requires --client pi")
        targets = store.frontend_targets(args.model)
        if not targets:
            routes = [row for row in store.routes() if row["alias"] == args.model]
            if not routes:
                raise ValueError("Unknown model alias; check cliweave route list")
            if not any(row["enabled"] for row in routes):
                raise ValueError("All routes for this alias are disabled; check cliweave route list")
            raise ValueError("All accounts on enabled routes for this alias are disabled; check cliweave account list")
        if args.cache_prefix and (args.client != "codex" or {provider for provider, _ in targets} != {"codex"}):
            raise ValueError("--cache-prefix requires a Codex frontend and a Codex-only model alias")
        key, env = store.key("client"), dict(os.environ)
        url = args.url.rstrip("/")
        if args.client == "claude":
            binding = {"ANTHROPIC_BASE_URL": url, "ANTHROPIC_API_KEY": key, "ANTHROPIC_AUTH_TOKEN": ""}
            if args.reuse_thread:
                headers = env.get("ANTHROPIC_CUSTOM_HEADERS", "")
                binding["ANTHROPIC_CUSTOM_HEADERS"] = "\n".join(filter(None, (headers, "x-cliweave-thread-reuse: 1")))
            env.update(binding)
            # Keep the gateway key out of argv and process listings; remove temporary settings files on exit.
            with tempfile.NamedTemporaryFile(mode="w", suffix=".json", prefix="frontend-", dir=store.home) as settings:
                json.dump({"apiKeyHelper": "", "env": binding}, settings)
                settings.flush()
                command = [executable, "--settings", settings.name, "--model", args.model]
                if args.print_mode:
                    command += ["--print", "--output-format", "json"]
                if args.prompt is not None:
                    command += ["--", args.prompt]
                return subprocess.call(command, cwd=args.cwd, env=env)
        elif args.client == "pi":
            # Even after '--', Pi treats @paths as file attachments, not literal prompts.
            if args.prompt is not None and args.prompt.startswith("@"):
                raise ValueError("Pi frontend prompts cannot start with '@'")
            env["CLIWEAVE_CLIENT_KEY"] = key
            with tempfile.NamedTemporaryFile(mode="w", suffix=".ts", prefix="frontend-", dir=store.home) as extension:
                extension.write(_pi_extension(url, args.model, args.reuse_thread, targets))
                extension.flush()
                command = [executable, "--extension", extension.name, "--provider", "cliweave", "--model", args.model]
                if args.session_id:
                    command += ["--session-id", str(args.session_id)]
                if args.print_mode:
                    command += ["--print", "--mode", "json"]
                if args.prompt is not None:
                    command += ["--", args.prompt]
                if args.print_mode:
                    return _pi_print(command, args.cwd, env)
                return subprocess.call(command, cwd=args.cwd, env=env)
        else:
            env["CLIWEAVE_CLIENT_KEY"] = key
            settings = {"model_provider": "cliweave", "model": args.model, "model_providers.cliweave.name": "CliWeave",
                        "model_providers.cliweave.base_url": url + "/v1", "model_providers.cliweave.wire_api": "responses",
                        "model_providers.cliweave.env_key": "CLIWEAVE_CLIENT_KEY", "model_providers.cliweave.requires_openai_auth": False,
                        "model_providers.cliweave.supports_websockets": False, "web_search": "disabled"}
            if args.reuse_thread:
                settings["model_providers.cliweave.http_headers.x-cliweave-thread-reuse"] = "1"
            command = [executable, *[p for k, v in settings.items() for p in ("-c", f"{k}={json.dumps(v)}")]]
            if args.print_mode:
                command += ["exec", "--json", "--ephemeral"]
            if args.prompt is not None:
                command += ["--", args.prompt]
        model = _codex_front_model(targets, args.model, executable)
        if model or args.cache_prefix:
            from contextlib import ExitStack

            with ExitStack() as files:
                if args.cache_prefix:
                    from .codex_prefix import permit
                    env["CLIWEAVE_PREFIX"] = files.enter_context(permit(store.home, args.model, args.cwd))
                    command[1:1] = ["-c", 'model_providers.cliweave.env_http_headers.x-cliweave-cache-prefix="CLIWEAVE_PREFIX"']
                if model:
                    catalog = files.enter_context(tempfile.NamedTemporaryFile(mode="w", suffix=".json", prefix="frontend-", dir=store.home))
                    json.dump({"models": [model]}, catalog)
                    catalog.flush()
                    command[1:1] = ["-c", f"model_catalog_json={json.dumps(catalog.name)}", "-c", "features.apps=false"]
                    print("CliWeave: using Codex direct tools for this session; Code Mode, freeform apply_patch, "
                          "tool search and Apps are unavailable.", file=sys.stderr)
                return subprocess.call(command, cwd=args.cwd, env=env)
        os.chdir(args.cwd)
        os.execvpe(executable, command, env)
        return 0
    print(json.dumps(output, ensure_ascii=False))
    return 0
