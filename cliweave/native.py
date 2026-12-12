"""原生 CLI 渠道入口；原生登录不转换成网关 HTTP provider。

gateway/codex-gateway 是 Orchestra API 绑定，不在本项目支持。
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
                   "description": "沿用本机 agy 的原生登录与 ACP；不提取认证令牌"},
    "codex-official": {"transport": "native_cli", "authentication": "codex_chatgpt_login",
                       "description": "官方 Codex 的 ChatGPT 登录，不转发订阅凭据"},
    "codex-native": {"transport": "native_cli", "authentication": "native_configured",
                    "description": "沿用 Codex 本机配置，不要求网关，不证明连接为官方"},
    "gemini-native": {"transport": "native_cli", "authentication": "native_configured",
                      "description": "沿用 Gemini CLI 本机连接与认证，不要求网关，不代理订阅凭据"},
    "claude-native": {"transport": "native_cli", "authentication": "native_configured",
                     "description": "沿用 Claude Code 本机配置，不要求网关，不切换连接"},
    "claude-official": {
        "transport": "native_cli",
        "authentication": "claude_code_login",
        "description": "官方 Claude Code 自行认证和连接；不转发订阅令牌",
    },
}
# 显式覆盖当前进程和 --settings 的同一组键，防止文件中的旧绑定重新生效。
# 不改变 HOME/CLAUDE_CONFIG_DIR，不读取、复制或输出原生登录凭据。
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
        # 不使用 --bare/--setting-sources：用户与项目的权限、hooks 和沙箱继续生效，
        # 托管策略的优先级仍由官方客户端执行。
        return ([self.executable, *arguments] if self.channel in {"claude-native", "gemini-native", "agy-native"} else
                [self.executable, "--settings", json.dumps(self.settings), *arguments])


def prepare_session(channel: str, cwd: str, model: str | None = None,
                    gateway_url: str | None = None) -> SuperSession:
    if channel in _GATEWAY_CHANNELS:
        raise ValueError("gateway/codex-gateway 是 Orchestra API 绑定，CliWeave 只支持原生渠道")
    if channel not in CHANNELS:
        raise ValueError("未知原生渠道")
    if channel == "agy-native":
        workspace = Path(cwd).expanduser().resolve()
        executable = shutil.which("agy")
        if not workspace.is_dir() or not executable:
            raise ValueError("需要已有项目目录及本机 agy 客户端")
        if model is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", model):
            raise ValueError("agy 模型标识无效")
        return SuperSession(channel, str(workspace), model or "", executable, {}, dict(os.environ))
    if channel == "gemini-native":
        from .gemini_session import prepare_gemini_session

        return prepare_gemini_session(cwd, model)
    if channel.startswith("codex-"):
        from .codex_session import prepare_codex_session

        return prepare_codex_session(channel, cwd, model)
    workspace = Path(cwd).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("--cwd 必须是存在的项目目录")
    executable = shutil.which("claude")
    if executable is None:
        raise ValueError("未找到官方 Claude Code；请先安装官方客户端并确保 claude 在 PATH 中")
    selected_model = model or "claude-opus-5-5"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/\[\]-]{0,127}", selected_model):
        raise ValueError("--model 必须是模型标识，不接受命令参数或空白")
    if channel == "claude-official" and not (
        selected_model in {"opus", "sonnet", "haiku", "fable", "opusplan"}
        or selected_model.startswith("claude-")
    ):
        raise ValueError("官方渠道需要 Claude 模型 ID 或原生别名，不能使用网关 alias")

    if channel == "claude-native":
        # 不预检或改写既有连接；未指定模型时保留原生默认模型。
        return SuperSession(channel, str(workspace), model or "", executable, {}, dict(os.environ))
    binding = dict(_ROUTE_RESET)
    settings: dict = {"apiKeyHelper": "", "customHeadersHelper": "", "env": binding}
    binding.update(ANTHROPIC_BASE_URL=OFFICIAL_ENDPOINT,
                   ANTHROPIC_API_KEY="", ANTHROPIC_AUTH_TOKEN="")
    # 禁止继承网关配置的跨模型回退；账号/渠道选择不由失败后的自动重放承担。
    settings["fallbackModel"] = []
    settings["modelOverrides"] = {selected_model: selected_model}
    environment = {**os.environ, **binding}
    # 不移除 CLAUDECODE、权限/沙箱标记或任何原生嵌套保护。
    return SuperSession(channel, str(workspace), selected_model, executable, settings, environment)


def _require_native(channel: str) -> None:
    if channel not in CHANNELS:
        raise ValueError("CliWeave 只支持原生渠道；gateway/codex-gateway 留在 Orchestra")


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
                    "error": {"code": "official_login_required", "message": "Codex 原生认证未确认"}}, 1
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
                                             "message": "官方认证状态查询超时；未启动模型任务"})
        return result, 1
    except OSError:
        result.update(status="error", error={"code": "cli_unavailable",
                                             "message": "无法执行官方 Claude Code"})
        return result, 1
    result["native_exit_code"] = process.returncode
    try:
        payload = json.loads(process.stdout)
        if not isinstance(payload, dict):
            raise TypeError("认证状态不是对象")
    except (ValueError, TypeError):
        result.update(status="error", error={"code": "invalid_auth_status",
                                             "message": "官方客户端未返回有效认证 JSON；请检查客户端版本及原生策略"})
        return result, 1
    # 仅选择无凭据、无个人身份的字段；原始 stdout/stderr 不落盘、不转发。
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
            "message": "未确认 Claude 原生订阅认证；请先完成 claude-official 原生登录。"
                       "若托管策略要求其他渠道，请联系管理员；不会自动改用 API/CPA。",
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
            raise ValueError("--login 仅用于 claude-official；其他渠道继续使用各自认证入口")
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
    # 直接交接终端和 PID；不自建后台任务，不代理权限，不在退出后切渠道重放。
    os.execvpe(session.executable, session.command(*arguments), session.environment)
