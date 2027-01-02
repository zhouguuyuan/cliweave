"""Verify account lifecycle and temporary frontend bindings through user-facing commands."""
import json
import subprocess
from pathlib import Path

import pytest

from cliweave import cli
from cliweave.accounts import Store


def test_isolated_account_login_discovery_and_remove(tmp_path, monkeypatch, capsys):
    home = str(tmp_path / "state")
    assert cli.main(["account", "--home", home, "add", "work", "--provider", "codex", "--isolated"]) == 0
    account = Store(home).account("work")
    assert Path(account.directory).is_dir()
    assert cli.main(["account", "--home", home, "disable", "work"]) == 0
    assert not Store(home).account("work").enabled
    async def models(account):
        return {"data": [{"id": "native-fixture"}], "generation_verified": False}
    monkeypatch.setattr("cliweave.management.native_models", models)
    assert cli.main(["account", "--home", home, "models", "work", "--register"]) == 0
    assert Store(home).routes()[0]["alias"] == "codex/native-fixture"
    assert cli.main(["account", "--home", home, "remove", "work"]) == 0
    assert Path(account.directory).is_dir()
    assert Store(home).routes() == []
    assert "native_credentials_deleted" in capsys.readouterr().out


def test_quota_and_local_resets_do_not_reset_provider_or_enable_account(tmp_path, monkeypatch, capsys):
    store = Store(tmp_path)
    store.add_account("work", "codex")
    store.enable("work", False)
    async def quota(account):
        return {"source": "codex", "status": "known", "checked_at": 123,
                "ordinary_usage_allowed": False, "windows": []}
    monkeypatch.setattr("cliweave.quotas.query_quota", quota)
    args = ["account", "--home", str(tmp_path)]
    assert cli.main([*args, "quota", "work"]) == 0
    capsys.readouterr()
    assert cli.main([*args, "reset-state", "work"]) == 0
    assert cli.main([*args, "reset-usage", "work"]) == 0
    row = Store(tmp_path).accounts()[0]
    assert row["enabled"] is False
    assert row["quota"]["ordinary_usage_allowed"] is False
    assert row["quota"]["checked_at"] == 123


@pytest.mark.parametrize("client", ["claude", "codex"])
@pytest.mark.parametrize("reuse", [False, True])
def test_frontend_uses_native_permissions_without_leaking_key_in_argv(tmp_path, monkeypatch, client, reuse):
    store = Store(tmp_path / "state")
    store.add_account("backend", "codex")
    store.route("coding", "backend", "native-fixture")
    key = store.key("client")
    monkeypatch.setattr("cliweave.account_cli.shutil.which", lambda name: "/native/" + name)
    calls = []
    def execute(executable, command, environment):
        calls.append((command, environment))
    def call(command, cwd, env):
        calls.append((command, env))
        path = Path(command[command.index("--settings") + 1])
        assert json.loads(path.read_text())["env"]["ANTHROPIC_API_KEY"] == key
        assert path.stat().st_mode & 0o077 == 0
        return 0
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: subprocess.CompletedProcess(a, 2))
    monkeypatch.setattr("cliweave.account_cli.os.execvpe", execute)
    monkeypatch.setattr("subprocess.call", call)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    flags = ["--reuse-thread"] if reuse else []
    assert cli.main(["front", "--client", client, "--home", str(store.home), "--model", "coding", "--cwd", str(tmp_path),
                     "--print", "--prompt", "OK", *flags]) == 0
    argv, env = calls[0]
    assert ('model_providers.cliweave.http_headers.x-cliweave-thread-reuse="1"' in argv) == (reuse and client == "codex")
    assert (env.get("ANTHROPIC_CUSTOM_HEADERS") == "x-cliweave-thread-reuse: 1") == (reuse and client == "claude")
    assert key not in " ".join(argv)
    assert not any("x-cliweave-cache-prefix" in arg for arg in argv)
    assert not any("skip-permissions" in arg or "bypass" in arg for arg in argv)
    if client == "codex":
        assert env["CLIWEAVE_CLIENT_KEY"] == key
        assert "exec" in argv and "--ephemeral" in argv
    else:
        assert env["ANTHROPIC_API_KEY"] == key
        assert not list(store.home.glob("frontend-*.json"))


@pytest.mark.parametrize("reuse", [False, True])
def test_pi_frontend_uses_a_private_extension_without_the_key(tmp_path, monkeypatch, capsys, reuse):
    store = Store(tmp_path / "state")
    store.add_account("backend", "codex")
    store.route("codex/native-fixture", "backend", "native-fixture")
    key = store.key("client")
    monkeypatch.setattr("cliweave.account_cli.shutil.which", lambda name: "/native/" + name)
    seen = {}
    def call(command, cwd, env):
        path = Path(command[command.index("--extension") + 1])
        seen.update(command=command, env=env, source=path.read_text(), mode=path.stat().st_mode)
        return 0
    monkeypatch.setattr("cliweave.account_cli._pi_print", call)
    monkeypatch.setattr("subprocess.call", call)
    flags = ["--reuse-thread"] if reuse else []
    assert cli.main(["front", "--client", "pi", "--home", str(store.home), "--model", "codex/native-fixture",
                     "--cwd", str(tmp_path), "--print", "--prompt", "OK", *flags]) == 0
    argv, source = seen["command"], seen["source"]
    assert argv[0] == "/native/pi" and argv[-1] == "OK" and "--print" in argv
    assert argv[argv.index("--provider") + 1] == "cliweave" and argv[argv.index("--model") + 1] == "codex/native-fixture"
    assert seen["env"]["CLIWEAVE_CLIENT_KEY"] == key and key not in " ".join(argv) and key not in source
    assert 'apiKey: "$CLIWEAVE_CLIENT_KEY"' in source and 'input: ["text"]' in source
    assert seen["mode"] & 0o077 == 0 and '"http://127.0.0.1:47321"' in source and "session_id" in source
    assert ('"x-cliweave-thread-reuse": "1"' in source) == reuse
    assert not list(store.home.glob("frontend-*"))
    args = ["front", "--client", "pi", "--home", str(store.home), "--model", "codex/native-fixture", "--cwd", str(tmp_path)]
    sid = "11a26f37-9dbb-436a-9a56-e2376db337c8"
    assert cli.main([*args, "--session-id", sid, "--prompt=--help"]) == 0
    assert seen["command"][-4:] == ["--session-id", sid, "--", "--help"]
    seen.clear()
    assert cli.main([*args, "--prompt=@local"]) == 2
    assert "cannot start" in capsys.readouterr().err and not seen
    assert cli.main([*args, "--client", "codex", "--session-id", sid]) == 2
    assert "requires --client pi" in capsys.readouterr().err and not seen


def test_pi_vision_only_for_enabled_claude_routes(tmp_path, monkeypatch, capsys):
    store = Store(tmp_path / "state")
    store.add_account("local", "claude")
    store.add_account("other", "codex")
    monkeypatch.setattr("cliweave.account_cli.shutil.which", lambda name: "/native/" + name)
    sources = []

    def call(command, cwd, env):
        sources.append(Path(command[command.index("--extension") + 1]).read_text())
        return 0

    monkeypatch.setattr("subprocess.call", call)
    args = ["front", "--client", "pi", "--home", str(store.home), "--model", "coding"]
    assert cli.main(args) == 2 and "Unknown model alias" in capsys.readouterr().err
    store.route("coding", "local", "opus", enabled=False)
    assert cli.main(args) == 2 and "routes for this alias are disabled" in capsys.readouterr().err
    store.route("coding", "local", "opus")
    store.enable("local", False)
    assert cli.main(args) == 2 and "accounts on enabled routes" in capsys.readouterr().err
    assert not sources and store.routes()[0]["uses"] == 0
    store.enable("local", True)
    store.route("coding", "other", "fixture")
    assert cli.main(args) == 0 and 'input: ["text"]' in sources[-1]
    store.enable("other", False)
    assert cli.main(args) == 0 and 'input: ["text", "image"]' in sources[-1]


@pytest.mark.parametrize("reasons,settled,code,expected", [
    (["toolUse", "stop"], False, 0, 0), (["error", "stop"], False, 0, 0),
    (["error"], False, 0, 1), (["length"], False, 0, 1), (["stop"], True, 0, 1),
    (["stop"], None, 0, 1), ([], False, 0, 1), (["stop"], False, 7, 7),
])
def test_pi_json_exit_tracks_final_assistant_and_settlement(capsysbinary, reasons, settled, code, expected):
    import os
    import sys
    from cliweave.account_cli import _pi_print

    events = [{"type": "message_end", "message": {"role": "assistant", "stopReason": reason, "content": "π\u2028图"}}
              for reason in reasons]
    if settled is not None:
        events.append({"type": "agent_settled", "aborted": settled})
    wire = b"".join(json.dumps(e, ensure_ascii=False).encode() + b"\n" for e in events)
    script = f"import sys; sys.stdout.buffer.write({wire!r}); sys.exit({code})"
    assert _pi_print([sys.executable, "-c", script], Path.cwd(), os.environ) == expected
    assert capsysbinary.readouterr().out == wire


def test_codex_direct_catalog_is_private_and_only_for_the_selected_model(tmp_path, monkeypatch):
    store = Store(tmp_path / "state")
    store.add_account("backend", "codex")
    store.route("coding", "backend", "native-fixture")
    store.add_account("disabled", "claude")
    store.route("coding", "disabled", "other")
    store.enable("disabled", False)
    assert store.frontend_targets("coding") == {("codex", "native-fixture")}
    native = {"slug": "native-fixture", "tool_mode": "code_mode_only", "supports_search_tool": True,
              "apply_patch_tool_type": "freeform", "guardian": {"mandatory": True}, "base_instructions": "keep"}
    def bundled(command, **kw):
        assert command == ["/native/codex", "debug", "models", "--bundled"] and "env" not in kw
        return subprocess.CompletedProcess(command, 0, json.dumps({"models": [{"slug": "other"}, native]}))
    def launch(command, cwd, env):
        path = Path(json.loads(next(a.split("=", 1)[1] for a in command if a.startswith("model_catalog_json="))))
        assert path.stat().st_mode & 0o077 == 0
        assert json.loads(path.read_text())["models"] == [{**native, "slug": "coding", "display_name": "coding",
            "tool_mode": "direct", "apply_patch_tool_type": None, "supports_search_tool": False}]
        assert "features.apps=false" in command and "exec" in command and cwd == str(tmp_path)
        assert env["CLIWEAVE_CLIENT_KEY"] == store.key("client") and store.key("client") not in " ".join(command)
        assert not any("approval" in a or "sandbox" in a or "bypass" in a for a in command)
        return 17
    monkeypatch.setattr("cliweave.account_cli.shutil.which", lambda _: "/native/codex")
    monkeypatch.setattr(subprocess, "run", bundled)
    monkeypatch.setattr(subprocess, "call", launch)
    assert cli.main(["front", "--client", "codex", "--home", str(store.home), "--model", "coding", "--cwd", str(tmp_path),
                     "--print", "--prompt", "OK"]) == 17
    assert not list(store.home.glob("frontend-*.json"))


def test_prefix_requires_explicit_codex_front_and_private_live_permit(tmp_path, monkeypatch):
    from cliweave.codex_prefix import permitted_project

    store = Store(tmp_path / "state")
    store.add_account("a", "codex")
    store.route("m", "a", "fixture")
    monkeypatch.setattr("cliweave.account_cli.shutil.which", lambda name: "/native/" + name)
    monkeypatch.setattr("cliweave.account_cli._codex_front_model", lambda *a: None)
    markers = []

    def launch(command, cwd, env):
        marker = env["CLIWEAVE_PREFIX"]
        markers.append(marker)
        assert 'model_providers.cliweave.env_http_headers.x-cliweave-cache-prefix="CLIWEAVE_PREFIX"' in command
        assert marker not in " ".join(command) and not (store.home / marker).stat().st_mode & 0o077
        assert permitted_project(store.home, "m", marker)
        with pytest.raises(ValueError):
            permitted_project(store.home, "other", marker)
        return 17

    monkeypatch.setattr(subprocess, "call", launch)
    args = ["front", "--cache-prefix", "--home", str(store.home), "--model", "m", "--cwd", str(tmp_path), "--client"]
    assert cli.main([*args, "claude"]) == 2
    assert cli.main([*args, "codex"]) == 17
    with pytest.raises(ValueError):
        permitted_project(store.home, "m", markers[0])
    store.add_account("b", "claude")
    store.route("m", "b", "other")
    assert cli.main([*args, "codex"]) == 2
    assert len(markers) == 1


def test_frontend_rejects_remote_origin_before_launch(tmp_path, monkeypatch):
    store = Store(tmp_path)
    monkeypatch.setattr("cliweave.account_cli.os.execvpe", lambda *a: pytest.fail("Must not start"))
    assert cli.main(["front", "--client", "codex", "--home", str(store.home), "--model", "coding", "--url", "https://example.com"]) == 2
