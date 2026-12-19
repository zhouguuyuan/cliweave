"""Account registration never touches native credentials; route selection completes before requests start."""
import os
import stat

import pytest

from cliweave import nodes
from cliweave.accounts import Store


def test_profiles_and_keys_are_private_and_persistent(tmp_path):
    store = Store(tmp_path / "state")
    native = tmp_path / "native"
    native.mkdir()
    secret = native / "credentials"
    secret.write_text("Do not read or modify")
    store.add_account("one", "codex", str(native))
    account = store.account("one")
    assert account.environment == {"CODEX_HOME": str(native), **nodes.fingerprint_environment(account)}
    assert store.key("client") != store.key("management")
    assert stat.S_IMODE(os.stat(store.home / "client.key").st_mode) == 0o600
    reopened = Store(store.home)
    assert reopened.account("one").provider == "codex"
    reopened.remove("one")
    assert secret.read_text() == "Do not read or modify"
    assert reopened.accounts() == []


def test_pool_selection_disable_and_usage(tmp_path):
    store = Store(tmp_path)
    for name in ("one", "two"):
        directory = tmp_path / name
        directory.mkdir()
        store.add_account(name, "claude", str(directory))
        store.route("brain", name, "claude-sonnet-5-5")
    selected = [store.select("brain").account.id for _ in range(4)]
    assert selected == ["one", "two", "one", "two"]
    target = store.select("brain")
    store.enable("one", False)
    assert store.select("brain").account.id == "two"
    # Enable/disable does not change an already-selected target; callers can finish the active session.
    assert target.account.id == "one"
    store.record(target, "success", {"input_tokens": 9, "output_tokens": 2})
    assert store.statistics()[0]["input_tokens"] == 9
    store.enable("two", False)
    assert store.models() == []
    with pytest.raises(ValueError):
        store.select("brain")


def test_invalid_duplicate_and_unknown_targets(tmp_path):
    store = Store(tmp_path)
    for value in ("../bad", "", "bad name"):
        with pytest.raises(ValueError):
            store.add_account(value, "claude")
    store.add_account("one", "claude")
    with pytest.raises(ValueError):
        store.add_account("two", "claude")
    with pytest.raises(ValueError):
        store.add_account("agy", "unknown")
    with pytest.raises(ValueError):
        store.route("alias", "missing", "model")
    with pytest.raises(ValueError):
        store.route("alias", "one", "--inject x")
    store.route("alias", "one", "claude-sonnet-5-5")
    store.remove("one")
    assert store.models() == [] and store.routes() == []


def test_symlink_state_and_key_rejected(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError):
        Store(link)
    store = Store(real)
    (real / "client.key").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError):
        store.key("client")
