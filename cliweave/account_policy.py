"""Host-owned actions for the three catalog account plugins. Never load plugin code."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
import uuid

from .codex_auth import DeactivatedAccount
from .market import account_plugins, require_plugin
from .quotas import codex_connection, codex_quota, snapshot

LOG = logging.getLogger(__name__)
READ_LIMITS = 'account/rateLimits/read'
CONSUME = 'account/rateLimitResetCredit/consume'


def assign(db, account_id, policy):
    require_plugin(db, 'account-policy')
    if (not isinstance(policy, dict) or set(policy) != {'auto_reset', 'remove_invalid'}
            or not all(type(flag) is bool for flag in policy.values())):
        raise ValueError('policy requires auto_reset and remove_invalid booleans')
    if not db.execute("SELECT 1 FROM accounts WHERE id=? AND provider='codex'", (account_id,)).fetchone():
        raise ValueError('Account policies require a Codex account')
    db.execute('''INSERT INTO account_policies(account_id,auto_reset,remove_invalid) VALUES(?,?,?)
                  ON CONFLICT(account_id) DO UPDATE SET auto_reset=excluded.auto_reset,
                  remove_invalid=excluded.remove_invalid''', (account_id, policy['auto_reset'], policy['remove_invalid']))


def login_complete(store, account):
    # A deliberate opt-out (both switches off) survives the next sign-in.
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        plugins = account_plugins(db)
        if plugins['gpt-login'] and plugins['account-policy']:
            db.execute('''INSERT OR IGNORE INTO account_policies(account_id,auto_reset,remove_invalid)
                          SELECT id,1,1 FROM accounts WHERE id=? AND created=? AND provider='codex'
                          AND directory IS NOT NULL''', (account.id, account.registered_at))


def _active(db, account):
    if account.provider != 'codex' or not account_plugins(db)['account-policy']:
        return None
    return db.execute('''SELECT p.auto_reset,p.remove_invalid FROM accounts a
                         LEFT JOIN account_policies p ON p.account_id=a.id
                         WHERE a.id=? AND a.created=? AND a.enabled=1''',
                      (account.id, account.registered_at)).fetchone()


def assigned(store, account):
    with store.db() as db:
        row = _active(db, account)
        return bool(row and any(row))


def _record(store, account, result):
    with store.db() as db:
        db.execute('''UPDATE account_policies SET last_result=? WHERE account_id IN
                      (SELECT id FROM accounts WHERE id=? AND created=?)''',
                   (result, account.id, account.registered_at))


def _deactivated(store, account):
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        row = _active(db, account)
        if not row or not row['remove_invalid']:
            return False
        db.execute('DELETE FROM routes WHERE account_id=?', (account.id,))
        db.execute('DELETE FROM accounts WHERE id=?', (account.id,))
    LOG.info('Removed deactivated Codex registration %s; native profile preserved', account.id)
    return True


def _claim(store, account, quota, manual):
    now = time.time()
    weekly = None
    if quota['account_week_count'] == 1:
        weekly = next((w for w in quota['windows'] if w['scope'] == 'account'
                       and w['duration_minutes'] == 10080
                       and now < (w['resets_at'] or 0) <= now + 604800 + 300), None)
    if not manual and (not weekly or weekly['remaining_percent'] >= 50):
        return None, 'monitoring'
    credits = quota['reset_credits_available']
    if credits is None:
        return None, 'creditsUnknown'
    if credits < 1:
        return None, 'noCredit'
    deadline = weekly['resets_at'] if weekly else 0
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        row = _active(db, account)
        if not row or not (manual or row['auto_reset']):
            return None, 'notAssigned'
        previous = db.execute('SELECT * FROM reset_attempts WHERE account_id=?', (account.id,)).fetchone()
        # Claim before native I/O. A timeout or process exit is not proof that no credit was spent.
        # 以首次记录的窗口为准，避免上游微调结束时间后重复扣次。
        if previous:
            if now - previous['started'] < 75 or (not manual and previous['deadline'] > now):
                return None, 'alreadyAttempted'
            deadline = max(deadline, previous['deadline'])
        key = str(uuid.uuid4())
        db.execute('INSERT OR REPLACE INTO reset_attempts VALUES(?,?,?,?)', (account.id, deadline, key, time.time()))
    return key, None


async def refresh(store, account, *, manual=False):
    """Read the live account on one native connection; never act on cached observations."""
    with store.db() as db:
        row = _active(db, account)
        if not row or not (manual or any(row)):
            raise ValueError('Enable account-policy and select an enabled Codex account')
    try:
        async with codex_connection(account) as rpc:
            try:
                quota = codex_quota(await rpc.request(READ_LIMITS, {}))
            except DeactivatedAccount:
                if not manual and _deactivated(store, account):
                    return {'outcome': 'removed', 'removed': True, 'native_credentials_deleted': False}
                raise
            store.save_quota(account.id, quota, registered_at=account.registered_at)
            key, outcome = _claim(store, account, quota, manual)
            if key:
                _record(store, account, 'outcomeUnknown')
                try:
                    reply = await rpc.request(CONSUME, {'idempotencyKey': key})
                    outcome = reply.get('outcome') if isinstance(reply, dict) else None
                    if outcome not in ('reset', 'nothingToReset', 'noCredit', 'alreadyRedeemed'):
                        outcome = 'outcomeUnknown'
                except (ValueError, OSError, TimeoutError):
                    outcome = 'outcomeUnknown'
                _record(store, account, outcome)
                try:
                    quota = codex_quota(await rpc.request(READ_LIMITS, {}))
                except (ValueError, OSError, TimeoutError):
                    quota = snapshot('native', status='error', error='post_reset_refresh_failed')
                quota = store.save_quota(account.id, quota, registered_at=account.registered_at)
            elif outcome not in ('alreadyAttempted', 'notAssigned'):
                _record(store, account, outcome)
            return {'outcome': outcome, 'quota': quota}
    except DeactivatedAccount:
        failure = 'account_deactivated'
    except (OSError, TimeoutError, ValueError):
        failure = 'native_quota_unavailable'
    _record(store, account, failure)
    quota = store.save_quota(account.id, snapshot('native', status='error', error=failure),
                             registered_at=account.registered_at)
    return {'outcome': failure, 'quota': quota}


async def monitor(store, busy):
    while True:
        try:
            with store.db() as db:
                ids = [r[0] for r in db.execute('''SELECT p.account_id FROM account_policies p
                        JOIN accounts a ON a.id=p.account_id WHERE a.enabled=1 AND (p.auto_reset OR p.remove_invalid)''')
                       ] if account_plugins(db)['account-policy'] else []
            for account_id in ids:
                try:
                    account = store.account(account_id)
                    if not busy(account_id) and assigned(store, account):
                        async with asyncio.timeout(75):
                            await refresh(store, account)
                except (ValueError, OSError, sqlite3.Error, TimeoutError) as exc:
                    LOG.warning('Account policy check failed for %s (%s)', account_id, type(exc).__name__)
        except sqlite3.Error:
            LOG.warning('Account policy registry unavailable')
        await asyncio.sleep(300)
