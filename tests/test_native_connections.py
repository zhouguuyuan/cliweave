"""Native channel and authentication boundaries; synthetic clients/monkeypatch only, without sign-in or inference."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cliweave import codex_session, gemini_session, native


@pytest.fixture
def installed(monkeypatch):
    monkeypatch.setattr(native.shutil, "which", lambda name: f"/synthetic/{name}")


def test_package_does_not_import_orchestra():
    root = Path(native.__file__).resolve().parent
    for path in root.glob("*.py"):
        assert "orchestra" not in path.read_text().replace("Orchestra", ""), path
    code = ("import sys, cliweave.native, cliweave.codex_auth, cliweave.official_auth, cliweave.gemini_session;"
            "assert not any(m == 'orchestra' or m.startswith('orchestra.') for m in sys.modules)")
    subprocess.run([sys.executable, "-c", code], check=True, cwd=root.parent, timeout=30)


def test_claude_official_clears_route_but_keeps_native_guard_home_and_rules(tmp_path, monkeypatch, installed):
    inherited = {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:8317",
        "ANTHROPIC_AUTH_TOKEN": "PRIVATE_GATEWAY_TOKEN",
        "ANTHROPIC_API_KEY": "PRIVATE_API_KEY",
        "ANTHROPIC_PROFILE": "paid-console",
        "ANTHROPIC_IDENTITY_TOKEN": "PRIVATE_FEDERATION_TOKEN",
        "ANTHROPIC_CUSTOM_HEADERS": "x-private: DO_NOT_FORWARD",
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "agentos-superior",
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "CLAUDE_CODE_SUBAGENT_MODEL": "agentos-subordinate",
        "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1",
        "CLAUDECODE": "native-nesting-guard",
        "HOME": str(tmp_path / "home"),
        "CLAUDE_CONFIG_DIR": str(tmp_path / "native-config"),
        "CLAUDE_CODE_OAUTH_TOKEN": "NATIVE_TOKEN_STAYS_WITH_OFFICIAL_CLI",
    }
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)
    before = dict(os.environ)
    session = native.prepare_session("claude-official", str(tmp_path))
    env = session.environment
    assert session.model == "claude-opus-5-5"
    assert env["ANTHROPIC_BASE_URL"] == native.OFFICIAL_ENDPOINT
    for key in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_PROFILE", "ANTHROPIC_IDENTITY_TOKEN",
                "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_SUBAGENT_MODEL"):
        assert env[key] == ""
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "0" and env["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"] == "0"
    for key in ("CLAUDECODE", "HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"):
        assert env[key] == inherited[key]
    assert set(native._ROUTE_RESET) <= set(session.settings["env"])
    assert session.settings["env"] == {key: env[key] for key in session.settings["env"]}
    assert session.settings["apiKeyHelper"] == "" and session.settings["fallbackModel"] == []
    assert not {"permissions", "sandbox", "hooks", "forceLoginMethod"} & session.settings.keys()
    command = " ".join(session.command("--model", session.model))
    assert "--bare" not in command and "--setting-sources" not in command and "skip-permissions" not in command
    assert "PRIVATE_" not in repr(session) and "NATIVE_TOKEN" not in repr(session)
    assert dict(os.environ) == before


@pytest.mark.parametrize("model", ["agentos-superior", "gpt-test", "--model=opus", "claude name"])
def test_claude_official_rejects_gateway_alias_and_flags(tmp_path, installed, model):
    with pytest.raises(ValueError):
        native.prepare_session("claude-official", str(tmp_path), model)


def test_claude_native_preserves_environment_and_has_no_settings(tmp_path, monkeypatch, installed):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://custom.invalid")
    monkeypatch.setenv("CLAUDECODE", "guard")
    session = native.prepare_session("claude-native", str(tmp_path))
    assert session.environment == dict(os.environ)
    assert session.model == "" and session.settings == {}
    assert session.command("x") == ["/synthetic/claude", "x"]
    result, code = native.session_status(session)
    assert code == 0 and result["status"] == "configured"
    assert result["authentication_verified"] is False and result["generation_verified"] is False


@pytest.mark.parametrize("method,logged_in,native_code,expected", [
    ("claude.ai", True, 0, 0), ("oauth_token", True, 0, 0),
    ("api_key", True, 0, 1), ("api_key_helper", True, 0, 1),
    ("third_party", True, 0, 1), ("claude.ai", False, 0, 1),
    ("claude.ai", "true", 0, 1), ("claude.ai", True, 1, 1),
    (None, True, 0, 1), ([], True, 0, 1), ({"token": "PRIVATE"}, True, 0, 1),
])
def test_claude_status_accepts_only_subscription_and_redacts_identity(
        tmp_path, monkeypatch, installed, method, logged_in, native_code, expected):
    session = native.prepare_session("claude-official", str(tmp_path))
    calls = []

    def status(command, **kwargs):
        calls.append(command)
        assert command[-2:] == ["auth", "status"]
        assert kwargs["cwd"] == str(tmp_path) and kwargs["env"] == session.environment
        return SimpleNamespace(returncode=native_code, stdout=json.dumps({
            "loggedIn": logged_in, "authMethod": method,
            "email": "PRIVATE_IDENTITY", "token": "PRIVATE_TOKEN"}), stderr="PRIVATE_DIAGNOSTIC")

    monkeypatch.setattr(native.subprocess, "run", status)
    result, code = native.session_status(session)
    assert code == expected and len(calls) == 1
    assert result["generation_verified"] is False
    assert "PRIVATE" not in json.dumps(result)
    assert result["status"] == ("authenticated" if expected == 0 else "error")


@pytest.mark.parametrize("stdout", ["not json", "[]", "null", "true"])
def test_malformed_claude_status_is_not_success(tmp_path, monkeypatch, installed, stdout):
    monkeypatch.setattr(native.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=stdout, stderr="secret"))
    result, code = native.session_status(native.prepare_session("claude-official", str(tmp_path)))
    assert code == 1 and result["error"]["code"] == "invalid_auth_status"


def test_claude_status_timeout_is_error(tmp_path, monkeypatch, installed):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("claude", 15)

    monkeypatch.setattr(native.subprocess, "run", timeout)
    result, code = native.session_status(native.prepare_session("claude-official", str(tmp_path)))
    assert code == 1 and result["error"]["code"] == "auth_status_timeout"


def _capture_exec(monkeypatch):
    calls = []
    monkeypatch.setattr(native.os, "chdir", lambda cwd: calls.append(cwd))
    monkeypatch.setattr(native.os, "execvpe", lambda *args: calls.append(args))
    return calls


def test_claude_exec_keeps_prompt_as_one_argument(tmp_path, monkeypatch, installed):
    session = native.prepare_session("claude-official", str(tmp_path), "opus")
    calls = _capture_exec(monkeypatch)
    native.replace_with_native(session, print_mode=True, prompt="--settings evil; $(false)", resume="id")
    assert calls[0] == str(tmp_path)
    executable, argv, env = calls[1]
    assert executable == "/synthetic/claude" and env == session.environment
    assert argv[-2:] == ["--", "--settings evil; $(false)"]
    assert "--resume=id" in argv and "--print" in argv


def test_native_exec_login_arguments(tmp_path, monkeypatch, installed):
    calls = _capture_exec(monkeypatch)
    native.replace_with_native(native.prepare_session("claude-official", str(tmp_path)), login=True)
    assert calls[1][1][-3:] == ["auth", "login", "--claudeai"] and "--model" not in calls[1][1]
    native.replace_with_native(native.prepare_session("codex-official", str(tmp_path)), login=True)
    assert calls[3][1][-2:] == ["login", "--device-auth"]
    for channel in ("claude-native", "codex-native", "gemini-native"):
        with pytest.raises(ValueError):
            native.replace_with_native(native.prepare_session(channel, str(tmp_path)), login=True)
    assert len(calls) == 4


def test_codex_official_overrides_connection_without_bypass(tmp_path, monkeypatch, installed):
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL"):
        monkeypatch.setenv(key, "PRIVATE_" + key)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    session = native.prepare_session("codex-official", str(tmp_path), "gpt-5")
    assert isinstance(session, codex_session.CodexSession)
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL"):
        assert key not in session.environment
    assert session.environment["CODEX_HOME"] == str(tmp_path / "codex-home")
    assert 'forced_login_method="chatgpt"' in session.overrides
    assert 'model_provider="openai"' in session.overrides
    command = session.command(*codex_session.codex_arguments(session, print_mode=True, prompt="--x"))
    joined = " ".join(command)
    assert "ignore" not in joined and "bypass" not in joined and "dangerously" not in joined
    assert command[-2:] == ["--", "--x"] and "--ephemeral" in command
    assert "PRIVATE_" not in repr(session)


def test_codex_native_preserves_configuration(tmp_path, monkeypatch, installed):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://custom.invalid")
    session = native.prepare_session("codex-native", str(tmp_path))
    assert session.environment == dict(os.environ) and session.overrides == ()
    assert session.command("exec") == ["/synthetic/codex", "exec"]
    result, code = native.session_status(session)
    assert code == 0 and result["status"] == "configured" and result["authentication_verified"] is False


def test_codex_official_status_uses_project_codex_auth(tmp_path, monkeypatch, installed):
    from cliweave import codex_auth

    async def authenticated(self):
        return {"channel": "codex-official", "status": "authenticated", "generation_verified": False}

    monkeypatch.setattr(codex_auth.CodexAuth, "status", authenticated)
    session = native.prepare_session("codex-official", str(tmp_path))
    result, code = native.session_status(session)
    assert code == 0 and result["status"] == "authenticated"

    async def failing(self):
        raise codex_auth.AuthFlowError(409, "PRIVATE detail")

    monkeypatch.setattr(codex_auth.CodexAuth, "status", failing)
    result, code = native.session_status(session)
    assert code == 1 and result["error"]["code"] == "official_login_required"
    assert "PRIVATE" not in json.dumps(result)


def test_codex_auth_status_against_synthetic_app_server(tmp_path, monkeypatch):
    from cliweave import codex_auth

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "codex"
    fake.write_text(f'''#!{sys.executable}
import json, sys
args = sys.argv[1:]
assert 'forced_login_method="chatgpt"' in args and "app-server" in args
for line in sys.stdin:
    row = json.loads(line)
    if "id" not in row:
        continue
    result = {{}}
    if row["method"] == "account/read":
        result = {{"account": {{"type": "chatgpt", "email": "PRIVATE@x", "planType": "plus"}},
                  "requiresOpenaiAuth": True}}
    print(json.dumps({{"id": row["id"], "result": result}}), flush=True)
''')
    fake.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    status = asyncio.run(codex_auth.CodexAuth().status())
    assert "PRIVATE" not in json.dumps(status)
    assert status["generation_verified"] is False


def test_gemini_native_preserves_configuration(tmp_path, monkeypatch, installed):
    monkeypatch.setenv("GEMINI_API_KEY", "NATIVE_CONFIG_STAYS")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "project")
    session = native.prepare_session("gemini-native", str(tmp_path), "gemini-2.5-pro")
    assert isinstance(session, native.SuperSession)
    assert session.environment == dict(os.environ) and session.settings == {}
    calls = _capture_exec(monkeypatch)
    native.replace_with_native(session, print_mode=True, prompt="task")
    _, argv, env = calls[1]
    assert argv == ["/synthetic/gemini", "--model", "gemini-2.5-pro", "--output-format", "json", "--prompt=task"]
    assert env == session.environment
    result, code = native.session_status(session)
    assert code == 0 and result["status"] == "configured" and result["authentication_verified"] is False
    assert gemini_session.prepare_gemini_session(str(tmp_path)).channel == "gemini-native"


@pytest.mark.parametrize("channel", ["gateway", "codex-gateway"])
def test_gateway_channels_are_rejected(tmp_path, monkeypatch, installed, channel):
    with pytest.raises(ValueError, match="Orchestra"):
        native.prepare_session(channel, str(tmp_path), gateway_url="http://127.0.0.1:9")
    fake = native.SuperSession(channel, str(tmp_path), "m", "/synthetic/claude", {}, {})
    with pytest.raises(ValueError):
        native.session_status(fake)
    monkeypatch.setattr(native.os, "execvpe", lambda *a: pytest.fail("must not exec"))
    with pytest.raises(ValueError):
        native.replace_with_native(fake)
    with pytest.raises(ValueError, match="Orchestra"):
        codex_session.prepare_codex_session("codex-gateway", str(tmp_path))
