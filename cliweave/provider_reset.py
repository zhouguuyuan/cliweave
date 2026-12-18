"""Official provider quota-reset redemption through the native Codex app-server protocol."""
from __future__ import annotations

import fcntl
import tempfile
import time
import uuid

from .codex_auth import CodexRPC
from .quotas import codex_quota, prepare_account_session

OUTCOMES = {"reset", "nothingToReset", "noCredit", "alreadyRedeemed"}


class ProviderResetError(ValueError):
    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or code)


def _credit_id(value):
    if value is None:
        return None
    if not isinstance(value, str) or not 1 <= len(value) <= 512 or not value.isprintable():
        raise ProviderResetError("invalid_credit", "Reset credit ID must be a non-empty printable string")
    return value


def _idempotency_key(value):
    if value is None:
        return str(uuid.uuid4())
    if not isinstance(value, str) or len(value) > 128:
        raise ProviderResetError("invalid_idempotency_key", "Idempotency key must be a UUID string")
    try:
        uuid.UUID(value)
    except ValueError as exc:
        raise ProviderResetError("invalid_idempotency_key", "Idempotency key must be a UUID string") from exc
    return value


def _next_credit(limits):
    summary = limits.get("rateLimitResetCredits")
    available = summary.get("availableCount") if isinstance(summary, dict) else None
    if type(available) is not int or available < 0:
        raise ProviderResetError("unknown_credits", "No reliable reset credit count")
    if not available:
        return None, 0
    credits = summary.get("credits")
    if credits is None:
        return None, available
    if isinstance(credits, list):
        for row in credits:
            if (isinstance(row, dict) and row.get("status") == "available"
                    and row.get("resetType") == "codexRateLimits"
                    and type(row.get("expiresAt")) is int and row["expiresAt"] > time.time()
                    and row.get("id")):
                return _credit_id(row["id"]), available
    raise ProviderResetError("unknown_credits", "No verified unexpired Codex credit")


async def consume_reset(account, *, store, idempotency_key=None, reserve=None):
    """Serialize CLI, API and scheduler redemption without queuing duplicate requests."""
    with (store.home / f".reset-{account.id}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ProviderResetError("reset_busy", "A reset is already in progress") from exc
        return await _consume(account, idempotency_key, reserve)


async def _consume(account, idempotency_key, reserve):
    if account.provider != "codex":
        raise ProviderResetError("unsupported_provider",
                                 "Official provider reset redemption is supported only for Codex accounts")
    key = _idempotency_key(idempotency_key)
    with tempfile.TemporaryDirectory(prefix="cliweave-reset-") as cwd:
        rpc = CodexRPC(prepare_account_session(account, cwd), account)
        try:
            await rpc.connect()
            limits = await rpc.request("account/rateLimits/read", {})
            selected, available = _next_credit(limits)
            if not available:
                return {"outcome": "noCredit", "attempted": False}
            if reserve is not None and (not selected or not reserve(codex_quota(limits))):
                return {"outcome": "skipped", "attempted": False}
            result = await rpc.request("account/rateLimitResetCredit/consume", {
                "creditId": selected, "idempotencyKey": key})
            outcome = result.get("outcome")
            if outcome not in OUTCOMES:
                raise ProviderResetError("invalid_response", "Official client returned an unexpected reset outcome")
            return {"outcome": outcome, "attempted": True}
        finally:
            await rpc.close()
