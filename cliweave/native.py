"""Native CLI channel entry points; native sign-in is not converted into a gateway HTTP provider.

gateway/codex-gateway are Orchestra API bindings, unsupported by this project.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

OFFICIAL_ENDPOINT = "https://api.anthropic.com"
CHANNELS = {
    "agy-native": {"transport": "native_cli", "authentication": "native_configured",
                   "description": "Reuse local agy native sign-in and ACP without extracting authentication tokens"},
    "codex-official": {"transport": "native_cli", "authentication": "codex_chatgpt_login",
                       "description": "Official Codex ChatGPT sign-in without forwarding subscription credentials"},
    "codex-native": {"transport": "native_cli", "authentication": "native_configured",
                    "description": "Reuse local Codex configuration; no gateway required and no claim that the connection is official"},
    "gemini-native": {"transport": "native_cli", "authentication": "native_configured",
                      "description": "Reuse local Gemini CLI connections and authentication without requiring a gateway or proxying subscription credentials"},
    "claude-native": {"transport": "native_cli", "authentication": "native_configured",
                     "description": "Reuse local Claude Code configuration without requiring a gateway or switching connections"},
    "claude-official": {
        "transport": "native_cli",
        "authentication": "claude_code_login",
        "description": "Official Claude Code handles its own authentication and connection without forwarding subscription tokens",
    },
}
# Override the same keys in the current process and --settings to prevent stale file bindings from taking effect again.
# Preserve HOME/CLAUDE_CONFIG_DIR; never read, copy, or output native sign-in credentials.
_ROUTE_RESET = {
    "ANTHROPIC_MODEL": "",
    "ANTHROPIC_DEFAULT_MODEL": "",
    "ANTHROPIC_SMALL_FAST_MODEL": "",
    "ANTHROPIC_SMALL_FAST_MODEL_AWS_REGION": "",
    "CLAUDE_CODE_SUBAGENT_MODEL": "",
    "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "0",
    "CLAUDE_CODE_USE_BEDROCK": "0",
    "CLAUDE_CODE_USE_VERTEX": "0",
    "CLAUDE_CODE_USE_FOUNDRY": "0",
    "ANTHROPIC_PROFILE": "",
    "ANTHROPIC_FEDERATION_RULE_ID": "",
    "ANTHROPIC_ORGANIZATION_ID": "",
    "ANTHROPIC_IDENTITY_TOKEN": "",
    "ANTHROPIC_IDENTITY_TOKEN_FILE": "",
    "ANTHROPIC_SERVICE_ACCOUNT_ID": "",
    "ANTHROPIC_WORKSPACE_ID": "",
    "ANTHROPIC_CUSTOM_HEADERS": "",
}
for _family in ("HAIKU", "SONNET", "OPUS", "FABLE"):
    for _suffix in ("MODEL", "MODEL_NAME"):
        _ROUTE_RESET[f"ANTHROPIC_DEFAULT_{_family}_{_suffix}"] = ""
_GATEWAY_CHANNELS = {"gateway", "codex-gateway"}


@dataclass(frozen=True)
class SuperSession:
    channel: str
    cwd: str
    model: str
    executable: str
    settings: dict = field(repr=False)
    environment: dict[str, str] = field(repr=False)
    target_id: str | None = None

    def command(self, *arguments: str) -> list[str]:
        # Do not use --bare/--setting-sources: user and project permissions, hooks, and sandboxes remain active;
        # the official client still enforces managed policy precedence.
        return ([self.executable, *arguments] if self.channel in {"claude-native", "gemini-native", "agy-native"} else
                [self.executable, "--settings", json.dumps(self.settings), *arguments])


def prepare_session(channel: str, cwd: str, model: str | None = None,
                    gateway_url: str | None = None) -> SuperSession:
    if channel in _GATEWAY_CHANNELS:
        raise ValueError("gateway/codex-gateway are Orchestra API bindings; CliWeave supports only native channels")
    if channel not in CHANNELS:
        raise ValueError("Unknown native channel")
    if channel == "agy-native":
        workspace = Path(cwd).expanduser().resolve()
        executable = shutil.which("agy")
        if not workspace.is_dir() or not executable:
            raise ValueError("An existing project directory and local agy client are required")
        if model is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", model):
            raise ValueError("Invalid agy model ID")
        return SuperSession(channel, str(workspace), model or "", executable, {}, dict(os.environ))
    if channel == "gemini-native":
        from .gemini_session import prepare_gemini_session

        return prepare_gemini_session(cwd, model)
    if channel.startswith("codex-"):
        from .codex_session import prepare_codex_session

        return prepare_codex_session(channel, cwd, model)
    workspace = Path(cwd).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("--cwd must point to an existing project directory")
    executable = shutil.which("claude")
    if executable is None:
        raise ValueError("Official Claude Code not found; install the official client and ensure claude is on PATH")
    selected_model = model or "claude-opus-5-5"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/\[\]-]{0,127}", selected_model):
        raise ValueError("--model requires a model identifier without command arguments or whitespace")
    if channel == "claude-official" and not (
        selected_model in {"opus", "sonnet", "haiku", "fable", "opusplan"}
        or selected_model.startswith("claude-")
    ):
        raise ValueError("The official channel requires a Claude model ID or native alias, not a gateway alias")

    if channel == "claude-native":
        # Do not preflight or rewrite existing connections; preserve the native default model when none is specified.
        return SuperSession(channel, str(workspace), model or "", executable, {}, dict(os.environ))
    binding = dict(_ROUTE_RESET)
    settings: dict = {"apiKeyHelper": "", "customHeadersHelper": "", "env": binding}
    binding.update(ANTHROPIC_BASE_URL=OFFICIAL_ENDPOINT,
                   ANTHROPIC_API_KEY="", ANTHROPIC_AUTH_TOKEN="")
    # Prevent inherited gateway cross-model fallback; account/channel selection must not rely on automatic replay after failure.
    settings["fallbackModel"] = []
    settings["modelOverrides"] = {selected_model: selected_model}
    environment = {**os.environ, **binding}
    # Do not remove CLAUDECODE, permission/sandbox markers, or native nesting protections.
    return SuperSession(channel, str(workspace), selected_model, executable, settings, environment)


def _require_native(channel: str) -> None:
    if channel not in CHANNELS:
        raise ValueError("CliWeave supports only native channels; gateway/codex-gateway remain in Orchestra")


def session_status(session: SuperSession) -> tuple[dict, int]:
    _require_native(session.channel)
    if session.channel in {"claude-native", "codex-native", "gemini-native", "agy-native"}:
        return {"channel": session.channel, **CHANNELS[session.channel], "status": "configured",
                "requested_model": session.model or None, "target_id": session.target_id,
                "generation_verified": False, "authentication_verified": False}, 0
    if session.channel == "codex-official":
        import asyncio

        from .codex_auth import CodexAuth

        try:
            status = asyncio.run(CodexAuth().status())
            return {**status, "target_id": session.target_id, "requested_model": session.model}, (
                0 if status["status"] == "authenticated" else 1)
        except ValueError:
            return {"channel": session.channel, "status": "error", "generation_verified": False,
                    "error": {"code": "official_login_required", "message": "Native Codex authentication unconfirmed"}}, 1
    result = {
        "channel": session.channel,
        **CHANNELS[session.channel],
        "requested_model": session.model,
        "target_id": session.target_id,
        "requested_endpoint": session.settings["env"]["ANTHROPIC_BASE_URL"],
        "generation_verified": False,
    }
    try:
        process = subprocess.run(
            session.command("auth", "status"), cwd=session.cwd, env=session.environment,
            capture_output=True, text=True, timeout=15, check=False,
        )
    except subprocess.TimeoutExpired:
        result.update(status="error", error={"code": "auth_status_timeout",
                                             "message": "Official authentication status query timed out; no model task started"})
        return result, 1
    except OSError:
        result.update(status="error", error={"code": "cli_unavailable",
                                             "message": "Cannot execute official Claude Code"})
        return result, 1
    result["native_exit_code"] = process.returncode
    try:
        payload = json.loads(process.stdout)
        if not isinstance(payload, dict):
            raise TypeError("Authentication status is not an object")
    except (ValueError, TypeError):
        result.update(status="error", error={"code": "invalid_auth_status",
                                             "message": "Official client did not return valid authentication JSON; check client version and native policy"})
        return result, 1
    # Select only fields without credentials or personal identity; do not persist or forward raw stdout/stderr.
    method = payload.get("authMethod")
    if not isinstance(method, str) or method not in {
        "none", "claude.ai", "oauth_token", "api_key", "api_key_helper", "third_party",
    }:
        method = "unknown"
    logged_in = payload.get("loggedIn") is True
    result["authentication_status"] = {"logged_in": logged_in, "method": method}
    valid = process.returncode == 0 and logged_in and method in {"claude.ai", "oauth_token"}
    result["status"] = "authenticated" if valid else "error"
    if not valid:
        result["error"] = {
            "code": "official_login_required",
            "message": "Native Claude subscription authentication is unconfirmed; complete native claude-official sign-in first."
                       "Contact the administrator if managed policy requires another channel; there is no automatic API/CPA fallback.",
        }
    return result, 0 if valid else 1


def replace_with_native(session: SuperSession, *, login: bool = False,
                        print_mode: bool = False, prompt: str | None = None,
                        resume: str | None = None) -> None:
    _require_native(session.channel)
    if session.channel == "agy-native":
        if login:
            arguments = ["acp", "--login"]
        else:
            arguments = ["--model", session.model] if session.model else []
            if print_mode:
                arguments += ["--print", prompt or "", "--output-format", "json"]
            elif prompt is not None:
                arguments += ["--prompt-interactive", prompt]
            if resume:
                arguments += ["--resume", resume]
        os.chdir(session.cwd)
        os.execvpe(session.executable, session.command(*arguments), session.environment)
        return
    if session.channel == "gemini-native":
        from .gemini_session import gemini_arguments

        arguments = gemini_arguments(session, login=login, print_mode=print_mode, prompt=prompt, resume=resume)
        os.chdir(session.cwd)
        os.execvpe(session.executable, session.command(*arguments), session.environment)
        return
    if session.channel in {"codex-official", "codex-native"}:
        from .codex_session import codex_arguments

        arguments = codex_arguments(session, login=login, print_mode=print_mode, prompt=prompt, resume=resume)
        os.chdir(session.cwd)
        os.execvpe(session.executable, session.command(*arguments), session.environment)
        return
    if login:
        if session.channel != "claude-official":
            raise ValueError("--login is only for claude-official; other channels retain their own authentication entry points")
        arguments = ["auth", "login", "--claudeai"]
    else:
        arguments = ["--model", session.model] if session.model else []
        if print_mode:
            arguments += ["--print", "--output-format", "json"]
        if resume:
            arguments.append(f"--resume={resume}")
        if prompt is not None:
            arguments += ["--", prompt]
    os.chdir(session.cwd)
    # Hand off the terminal and PID directly; do not create background tasks, proxy permissions, or replay through another channel after exit.
    os.execvpe(session.executable, session.command(*arguments), session.environment)
