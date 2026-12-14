"""Standalone argument and native handoff tests without provider model startup."""
import json
from types import SimpleNamespace

import pytest
import cliweave.cli as cli


def test_status_does_not_generate(monkeypatch, capsys):
    monkeypatch.setattr(cli, "prepare_session", lambda *a: SimpleNamespace(channel="claude-official"))
    monkeypatch.setattr(cli, "session_status", lambda session: ({"status": "authenticated", "generation_verified": False}, 0))
    monkeypatch.setattr(cli, "replace_with_native", lambda *a, **k: pytest.fail("Status queries must not start inference"))
    assert cli.main(["connect", "--status"]) == 0
    assert json.loads(capsys.readouterr().out)["generation_verified"] is False


def test_login_does_not_preflight_or_change_channel(monkeypatch):
    called = []
    monkeypatch.setattr(cli, "prepare_session", lambda *a: SimpleNamespace(channel="claude-official"))
    monkeypatch.setattr(cli, "session_status", lambda session: pytest.fail("Sign-in must not query authentication"))
    monkeypatch.setattr(cli, "replace_with_native", lambda session, **kwargs: called.append((session, kwargs)))
    assert cli.main(["connect", "--login"]) == 0
    assert called[0][1]["login"] is True


@pytest.mark.parametrize("args", [["serve", "--host", "0.0.0.0"], ["connect", "--login", "--status"],
                                  ["serve", "--max-sessions", "0"], ["serve", "--timeout", "nan"]])
def test_unsafe_or_invalid_options_rejected_before_model(args, monkeypatch):
    monkeypatch.setattr(cli, "prepare_session", lambda *a: pytest.fail("Invalid arguments must not start a connection"))
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2
