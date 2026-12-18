"""Per-account Codex weekly reset and non-destructive sign-in review."""
import asyncio
import json
import logging
import os
import time
import uuid

from . import market, provider_reset
from .quotas import number, query_quota as query_account_quota


async def check_account(account):
    from .management import account_status
    return await account_status(account)


def weekly_window(quota):
    if not isinstance(quota, dict) or quota.get("status") != "known":
        return None
    windows = quota.get("windows")
    if not isinstance(windows, list):
        return None
    matches = [w for w in windows if isinstance(w, dict) and w.get("scope") == "account"
               and w.get("id") in ("codex/primary", "codex/secondary")
               and w.get("duration_minutes") == 10080]
    if len(matches) != 1:
        return None
    window = matches[0]
    end = number(window.get("resets_at"), time.time(), 10**12)
    remaining = number(window.get("remaining_percent"))
    if end is None or remaining is None:
        return None
    return (f"{window['id']}:{int(end)}", remaining)


def _assigned(store, plugin_id, account_id):
    with store.db() as db:
        return db.execute("""SELECT a.created, d.updated FROM plugin_accounts d
            JOIN accounts a ON a.id=d.account_id JOIN plugins p ON p.id=d.plugin_id
            WHERE p.id=? AND a.id=? AND a.enabled AND p.enabled AND d.enabled
            AND d.feature='auto_reset' AND a.provider='codex'""", (plugin_id, account_id)).fetchone()


async def _reset(store, plugin_id, account):
    assignment = _assigned(store, plugin_id, account.id)
    if not assignment:
        return {"action": "assignment_changed"}
    async with asyncio.timeout(30):
        quota = await query_account_quota(account)
    if assignment != _assigned(store, plugin_id, account.id):
        return {"action": "assignment_changed"}
    store.save_quota(account.id, quota)
    weekly = weekly_window(quota)
    if weekly is None:
        return {"action": "weekly_window_missing"}
    window, remaining = weekly
    if remaining >= 50:
        return {"action": "above_threshold", "weekly_remaining": remaining}
    credits = quota.get("reset_credits_available")
    if type(credits) is not int or credits < 0:
        return {"action": "credits_unknown"}
    if not credits:
        return {"action": "no_credits"}

    def reserve(fresh):
        # Recheck the native snapshot and opt-in immediately before irreversible redemption.
        current = weekly_window(fresh)
        if not current or current[0] != window or current[1] >= 50:
            return False
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if assignment != _assigned(store, plugin_id, account.id):
                return False
            return bool(db.execute("""INSERT INTO policy_resets VALUES(?,?,'pending')
                ON CONFLICT(account_id) DO UPDATE SET window_key=excluded.window_key,outcome='pending'
                WHERE window_key<>excluded.window_key""", (account.id, window)).rowcount)

    with store.db() as db:
        previous = db.execute("SELECT outcome FROM policy_resets WHERE account_id=? AND window_key=?",
                              (account.id, window)).fetchone()
    if previous:
        return {"action": "already_attempted", "outcome": previous["outcome"]}
    key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"cliweave:account-policy:{plugin_id}:{account.id}:{window}"))
    async with asyncio.timeout(45):
        result = await provider_reset.consume_reset(account, store=store, idempotency_key=key, reserve=reserve)
    outcome = result["outcome"]
    if result["attempted"]:
        with store.db() as db:
            db.execute("UPDATE policy_resets SET outcome=? WHERE account_id=? AND window_key=?",
                       (outcome, account.id, window))
    action = {"action": "reset_consumed" if outcome == "reset" else "reset_not_consumed",
              "outcome": outcome, "weekly_remaining_before": [remaining]}
    if outcome in ("reset", "alreadyRedeemed"):
        try:
            async with asyncio.timeout(30):
                refreshed = await query_account_quota(account)
            if assignment == _assigned(store, plugin_id, account.id):
                store.save_quota(account.id, refreshed)
                after = weekly_window(refreshed)
                if after:
                    action["weekly_remaining_after"] = [after[1]]
        except Exception:
            action["refresh_failed"] = True
    return action


async def run_policy(store, plugin_id):
    plugin = market.capability(store, "account-policy")
    if not plugin or plugin["id"] != plugin_id:
        raise ValueError("Enable the account-policy plugin before running it")
    deployments = market.deployed(store, plugin_id)
    actions = []
    report = {"plugin_id": plugin_id, "checked_at": time.time(), "accounts": len(deployments), "actions": actions}
    for account_id, features in deployments.items():
        try:
            account = store.account(account_id)
        except ValueError:
            continue
        if "auth_review" in features:
            try:
                async with asyncio.timeout(30):
                    status = await check_account(account)
                if status.get("status") != "authenticated":
                    actions.append({"account_id": account_id, "feature": "auth_review", "action": "review_required"})
                    continue
            except Exception as exc:
                actions.append({"account_id": account_id, "feature": "auth_review",
                                "action": "check_error", "error": type(exc).__name__})
                continue
        if "auto_reset" in features:
            try:
                action = await _reset(store, plugin_id, account)
            except Exception as exc:
                action = {"action": "reset_error", "error": type(exc).__name__}
            actions.append({"account_id": account_id, "feature": "auto_reset", **action})
    with store.db() as db:
        db.execute("""INSERT INTO policy_reports SELECT id,? FROM plugins WHERE id=? AND enabled
            ON CONFLICT(plugin_id) DO UPDATE SET report=excluded.report""", (json.dumps(report), plugin_id))
    return report


def last_report(store, plugin_id):
    with store.db() as db:
        row = db.execute("SELECT report FROM policy_reports WHERE plugin_id=?", (plugin_id,)).fetchone()
    return json.loads(row[0]) if row else None


def policy_interval():
    try:
        value = float(os.environ.get("CLIWEAVE_POLICY_INTERVAL", "300"))
    except ValueError:
        return 300.0
    return min(86400.0, max(5.0, value))


async def policy_scheduler(store, interval, stop):
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except TimeoutError:
            pass
        try:
            plugin = market.capability(store, "account-policy")
            if plugin:
                await run_policy(store, plugin["id"])
        except Exception as exc:
            logging.getLogger(__name__).warning("Policy cycle failed: %s", type(exc).__name__)
