"""Native quota observations. Explicit credit redemption lives in account_policy."""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import shutil
import signal
import tempfile
import time
from dataclasses import replace
from datetime import datetime

from . import native
from .accounts import PROVIDERS
from .nodes import node_environment


class NativeQuotaError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def prepare_account_session(account, cwd, model=None):
    session = native.prepare_session(PROVIDERS[account.provider], cwd, model)
    return replace(session, environment={**session.environment, **account.environment})


def number(value, low=0, high=100):
    return value if type(value) in {int, float} and math.isfinite(value) and low <= value <= high else None


def timestamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            return parsed.timestamp() if parsed.tzinfo is not None else None
        except ValueError:
            return None
    return number(value, 0, 10**12)


def snapshot(source, windows=None, **extra):
    return {"source": source, "status": "known" if windows else "unknown", "checked_at": time.time(),
            "windows": windows or [], **extra}


def codex_quota(value):
    buckets = value.get("rateLimitsByLimitId")
    if not isinstance(buckets, dict) or not buckets:
        single = value.get("rateLimits")
        buckets = {single.get("limitId") or "codex": single} if isinstance(single, dict) else {}
    windows, plan = [], None
    account_weeks = 0
    for key, bucket in buckets.items():
        if not isinstance(bucket, dict):
            continue
        plan = bucket.get("planType") if isinstance(bucket.get("planType"), str) else plan
        for name in ("primary", "secondary"):
            window = bucket.get(name)
            if not isinstance(window, dict):
                continue
            duration = number(window.get("windowDurationMins"), 1, 10**7)
            if key == "codex" and duration == 10080:
                account_weeks += 1
            used = number(window.get("usedPercent"))
            if used is not None:
                windows.append({"id": f"{key}/{name}", "name": f"{key} / {name}", "used_percent": used,
                    "remaining_percent": 100 - used, "resets_at": timestamp(window.get("resetsAt")),
                    "duration_minutes": duration,
                    "scope": "account" if key == "codex" else "meter"})
    allowed = value.get("ordinaryUsageAllowed")
    credits = value.get("rateLimitResetCredits")
    return snapshot("codex:account/rateLimits/read", windows, plan=plan,
        account_week_count=account_weeks,
        ordinary_usage_allowed=allowed if type(allowed) is bool else None,
        reset_credits_available=credits.get("availableCount") if isinstance(credits, dict) and type(credits.get("availableCount")) is int else None,
        provider_reset_supported=False)


def agy_quota(value):
    command = value.get("command", {})
    if value.get("status") != "SUCCESS" or command.get("name") != "usage":
        return snapshot("agy:usage", error="invalid_native_usage_envelope")
    groups = command.get("data", {}).get("groups")
    buckets = []
    if isinstance(groups, dict):
        buckets = [{"id": k, **v} for k, v in groups.items() if isinstance(v, dict)]
    elif isinstance(groups, list):
        for group in groups:
            if isinstance(group, dict):
                buckets.extend(group.get("buckets", [group]))
    windows = []
    for bucket in buckets:
        if not isinstance(bucket, dict) or not isinstance(bucket.get("id"), str):
            continue
        remaining = number(bucket.get("remaining_fraction"), 0, 1)
        if bucket.get("disabled") is True:
            remaining = 0
        if remaining is not None:
            windows.append({"id": bucket["id"], "name": bucket["id"], "remaining_percent": round(remaining * 100, 4),
                "used_percent": round((1 - remaining) * 100, 4), "resets_at": timestamp(bucket.get("reset_time")),
                "scope": "meter", "disabled": bucket.get("disabled") is True})
    return snapshot("agy:usage", windows, provider_reset_supported=False)


def decode_usage(raw):
    # Native CLIs may print status lines before JSON; accept only usage command envelopes, never parse model balance text.
    text = raw.decode("utf-8")
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char == "{":
            try:
                value, _ = decoder.raw_decode(text[index:])
            except ValueError:
                continue
            if isinstance(value, dict) and value.get("command", {}).get("name") == "usage":
                return value
    raise ValueError("No native usage command result")


@contextlib.asynccontextmanager
async def codex_connection(account):
    from .codex_auth import CodexRPC
    with tempfile.TemporaryDirectory(prefix="cliweave-quota-") as cwd:
        rpc = CodexRPC(prepare_account_session(account, cwd), account)
        try:
            await rpc.connect()
            yield rpc
        finally:
            await rpc.close()


async def query_quota(account):
    if account.provider == "claude":
        return snapshot("claude:native_events", status="unsupported", error="readonly_quota_command_unavailable",
                        message="Native CLI provides no verified read-only quota command; native rate_limit_event during generation will update observations.")
    if account.provider == "codex":
        async with codex_connection(account) as rpc:
            return codex_quota(await rpc.request("account/rateLimits/read", {}))
    async with contextlib.AsyncExitStack() as resources:
        cwd = resources.enter_context(tempfile.TemporaryDirectory(prefix="cliweave-quota-"))
        if account.directory:
            return snapshot("agy:usage", status="unsupported", error="isolated_quota_command_unavailable",
                            message="This agy usage version does not declare a separate app-data-dir argument; default account quota will not be borrowed.")
        executable = shutil.which("agy")
        if not executable:
            raise ValueError("agy is not installed")
        proxy = await resources.enter_async_context(node_environment(account))
        process = await asyncio.create_subprocess_exec(executable, "usage", "--json", cwd=cwd,
            env={**os.environ, **proxy}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
        async def errors():
            prefix = bytearray()
            while chunk := await process.stderr.read(65536):
                if len(prefix) < 8192:
                    prefix.extend(chunk[:8192 - len(prefix)])
            return bytes(prefix).lower()
        stderr = asyncio.create_task(errors())
        try:
            async with asyncio.timeout(20):
                raw = bytearray()
                while chunk := await process.stdout.read(65536):
                    raw.extend(chunk)
                    if len(raw) > 1024 * 1024:
                        raise ValueError("Native quota output is too large")
                await process.wait()
                if process.returncode:
                    diagnostic = await stderr
                    code = "native_eligibility_denied" if b"eligibility check failed" in diagnostic else "native_quota_unavailable"
                    raise NativeQuotaError(code)
                return agy_quota(decode_usage(bytes(raw)))
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
            stderr.cancel()
            await asyncio.gather(stderr, return_exceptions=True)


def claude_observation(events):
    windows = []
    for info in events:
        kind = info.get("rateLimitType")
        utilization = number(info.get("utilization"), 0, 1)
        if isinstance(kind, str):
            windows.append({"id": kind, "name": kind, "used_percent": utilization * 100 if utilization is not None else None,
                            "remaining_percent": (1 - utilization) * 100 if utilization is not None else None,
                            "resets_at": timestamp(info.get("resetsAt")), "scope": "account",
                            "status": info.get("status")})
    return snapshot("claude:rate_limit_event", windows)
