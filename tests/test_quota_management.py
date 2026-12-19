"""Quota requires native evidence; local reset must neither override provider restrictions nor delete credentials."""
import asyncio
import json
import time

import httpx
import pytest

from cliweave.accounts import Account, Store
from cliweave.quotas import (
    NativeQuotaError,
    agy_quota,
    claude_observation,
    codex_quota,
    decode_usage,
    query_quota,
)
from cliweave.server import create_app


def codex_snapshot(allowed=False):
    return codex_quota({"ordinaryUsageAllowed": allowed, "accountId": "must-not-export", "rateLimitsByLimitId": {
        "codex": {"primary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": int(time.time() + 600)}, "planType": "reported-plan"}}})


def test_native_quota_parsers_do_not_guess_missing_percentages():
    value = codex_snapshot()
    assert value["windows"][0]["remaining_percent"] == 0
    assert value["ordinary_usage_allowed"] is False and value["plan"] == "reported-plan"
    assert "must-not-export" not in json.dumps(value)
    assert codex_quota({})["status"] == "unknown"
    invalid = codex_quota({"rateLimits": {"primary": {"usedPercent": True}}})
    assert invalid["windows"] == []
    raw = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [
        {"id": "gemini-5h", "remaining_fraction": .25, "reset_time": "2027-01-01T00:00:00Z"}]}]}}}
    assert agy_quota(raw)["windows"][0]["remaining_percent"] == 25
    assert decode_usage(b"Loading...\n" + json.dumps(raw).encode())["command"]["name"] == "usage"
    with pytest.raises(ValueError):
        decode_usage(b'{"result":"you have 100% quota"}')
    observed = claude_observation([{"rateLimitType": "five_hour", "status": "rejected", "resetsAt": 123}])
    assert observed["windows"][0]["remaining_percent"] is None


def test_passive_codex_limits_are_registration_scoped_and_never_change_admission(tmp_path):
    from cliweave.codex_bridge import CodexBridgeSession

    store = Store(tmp_path)
    store.add_account('a', 'codex')
    store.route('m', 'a', 'test')
    target = store.select('m')
    old, new = CodexBridgeSession(target), CodexBridgeSession(target)

    async def update(session, percent, meter='codex'):
        await session.native_event({'method': 'account/rateLimits/updated', 'params': {'rateLimits': {
            'limitId': meter, 'primary': {'usedPercent': percent, 'windowDurationMins': 300}}}})

    async def run():
        await update(old, 11)
        await update(new, 12)
        await update(new, True)
        await update(new, 97, 'other')
        store.save_quota('a', codex_snapshot(False))
        store.observe_session(new)
        store.observe_session(old)
        assert store.codex_rate_limits()['a']['windows'][0]['used_percent'] == 12
        with pytest.raises(ValueError):
            store.select('m')
        store.remove('a')
        store.add_account('a', 'codex')
        await update(old, 13)
        store.observe_session(old)
        assert store.codex_rate_limits() == {}
    asyncio.run(run())


def test_state_reset_never_overrides_provider_limits_or_enable(tmp_path):
    store = Store(tmp_path)
    store.add_account("a", "codex")
    store.route("model", "a", "native-model")
    target = store.select("model")
    store.note_result(target, error={"error": {"code": "rate_limit"}, "resets_at": time.time() + 300})
    store.save_quota("a", codex_snapshot(False))
    store.enable("a", False)
    result = store.bulk(["a"], "reset_state")
    row = store.accounts()[0]
    assert row["cooldown_until"] == 0 and row["last_error_code"] is None
    assert not row["enabled"] and row["quota"]["ordinary_usage_allowed"] is False
    assert result["provider_limits_reset"] is False
    store.enable("a", True)
    with pytest.raises(ValueError):
        store.select("model")
    # A failed query cannot turn native denial into permission; null does not prove recovery.
    store.save_quota("a", {"status": "error", "error": "probe_failed", "checked_at": time.time(), "windows": []})
    assert store.accounts()[0]["quota"]["refresh_error"] == "probe_failed"
    with pytest.raises(ValueError):
        store.select("model")
    store.save_quota("a", codex_quota({"ordinaryUsageAllowed": True, "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 10}}}))
    assert store.select("model").account.id == "a"


def test_preferences_weighted_routing_and_atomic_bulk(tmp_path):
    store = Store(tmp_path)
    for name in ("one", "two"):
        directory = tmp_path / name
        directory.mkdir()
        store.add_account(name, "codex", str(directory))
        store.route("alias", name, "native")
    store.configure_account("two", {"weight": 2, "tags": ["work"], "label": "Work account"})
    ids = [store.select("alias").account.id for _ in range(6)]
    assert ids.count("two") == 4 and ids.count("one") == 2
    store.configure_account("one", {"priority": 10, "label": ""})
    assert store.select("alias").account.id == "one"
    with pytest.raises(ValueError):
        store.bulk(["one", "missing"], "disable")
    assert all(row["enabled"] for row in store.accounts())
    with pytest.raises(ValueError):
        store.configure_account("one", {"weight": 0})
    store.bulk(["one", "two"], "remove")
    assert (tmp_path / "one").is_dir() and store.accounts() == []


def test_management_quota_bulk_and_packaged_assets(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.add_account("a", "codex")
    async def quota(account):
        return codex_snapshot(True)
    monkeypatch.setattr("cliweave.management.query_quota", quota)
    async def run():
        app = create_app(store=store, api_key="client", management_key="admin")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1", headers={"x-api-key": "admin"}) as c:
            assert (await c.post("/v0/management/accounts/a/quota")).json()["status"] == "known"
            assert (await c.patch("/v0/management/accounts/a", json={"label": "primary", "weight": 3})).status_code == 200
            assert (await c.post("/v0/management/accounts/bulk", json={"ids": ["a"], "action": "disable"})).status_code == 200
            overview = (await c.get("/v0/management/overview")).json()
            assert overview["accounts"] == 1 and overview["enabled_accounts"] == 0
            page = await c.get("/")
            assert "script-src 'self'" in page.headers["content-security-policy"]
            assert 'id="management-key" name=' not in page.text
            assert 'id="access-form" method="post"' in page.text
            assert r'pattern="[A-Za-z0-9][A-Za-z0-9_.\-]{0,95}"' in page.text
            assert (await c.get("/assets/console.js")).status_code == 200
            assert (await c.get("/assets/console.css")).status_code == 200
            assert (await c.get("/assets/registry.sqlite3")).status_code == 404
            add = await c.post("/v0/management/accounts", json={"id": "isolated", "provider": "agy", "isolated": True})
            assert add.status_code == 200 and (tmp_path / "profiles" / "isolated").is_dir()
    asyncio.run(run())


def test_agy_native_policy_denial_is_not_bypassed(tmp_path, monkeypatch):
    script = tmp_path / "agy"
    script.write_text("#!/bin/sh\nprintf 'Eligibility check failed: unavailable in your location' >&2\nexit 1\n")
    script.chmod(0o700)
    monkeypatch.setattr("cliweave.quotas.shutil.which", lambda command: str(script))
    async def run():
        with pytest.raises(NativeQuotaError) as exc:
            await query_quota(Account("a", "agy", None))
        assert exc.value.code == "native_eligibility_denied"
        unsupported = await query_quota(Account("b", "agy", str(tmp_path)))
        assert unsupported["status"] == "unsupported"  # Do not query through the default account
    asyncio.run(run())
