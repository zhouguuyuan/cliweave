"""Local Codex app-server authentication using only the official account protocol; external tokens are not accepted."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import sqlite3
import tempfile
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .codex_session import prepare_codex_session
from .official_auth import AuthFlowError
from .nodes import node_environment


def _public_status(result: dict) -> dict:
    account = result.get("account")
    authenticated = (isinstance(account, dict) and account.get("type") == "chatgpt"
                     and result.get("requiresOpenaiAuth") is True)
    return {"channel": "codex-official", "status": "authenticated" if authenticated else "error",
            "authentication_status": {"logged_in": authenticated,
                                      "method": "chatgpt" if authenticated else "unknown"},
            "generation_verified": False,
            **({} if authenticated else {"error": {"code": "official_login_required",
                "message": "Native Codex ChatGPT authentication is unconfirmed; sign in explicitly. API keys will not be used as a fallback"}})}


class DeactivatedAccount(ValueError):
    """Only explicit native account deactivation, never a generic auth failure."""


def _rpc_error(error):
    if isinstance(error, dict):
        data = error.get('data')
        if isinstance(data, dict):
            nested = data.get('error')
            if data.get('code') == 'account_deactivated' or (
                    isinstance(nested, dict) and nested.get('code') == 'account_deactivated'):
                return DeactivatedAccount('account_deactivated')
    return ValueError('Official client rejected the authentication request')


class CodexRPC:
    """Private stdio connection consuming only this process protocol; arbitrary RPC and commands are not exposed to HTTP callers."""
    def __init__(self, session, account=None):
        self.account = account
        self._network = contextlib.AsyncExitStack()
        self.session = session
        self.process = None
        self.reader = None
        self.pending: dict[int, asyncio.Future] = {}
        self.notifications = asyncio.Queue(maxsize=64)
        self.sequence = 0

    async def connect(self):
        proxy = await self._network.enter_async_context(node_environment(self.account))
        self.process = await asyncio.create_subprocess_exec(
            *self.session.command("app-server", "--listen", "stdio://"),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env={**self.session.environment, **proxy},
            cwd=self.session.cwd, start_new_session=True, limit=1024 * 1024,
        )
        self.reader = asyncio.create_task(self._read())
        await self.request("initialize", {"clientInfo": {"name": "cliweave", "version": "0.1.0"}})
        await self.send({"method": "initialized", "params": {}})
        return self

    async def send(self, row):
        self.process.stdin.write((json.dumps(row) + "\n").encode())
        await self.process.stdin.drain()

    async def request(self, method, params, timeout=15):
        self.sequence += 1
        request_id = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self.send({"id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout)
        finally:
            self.pending.pop(request_id, None)

    async def _read(self):
        try:
            while line := await self.process.stdout.readline():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise TypeError("Invalid protocol object")
                request_id = row.get("id")
                if "method" in row and request_id is not None:
                    # Authentication connections never answer execution or permission requests on behalf of users; reject unknown server requests explicitly.
                    await self.send({"id": request_id, "error": {"code": -32601,
                        "message": "Authentication connection does not execute tools"}})
                elif type(request_id) is int and request_id in self.pending:
                    future = self.pending[request_id]
                    if not future.done():
                        result = row.get("result")
                        if "error" in row or not isinstance(result, dict):
                            future.set_exception(_rpc_error(row.get("error")))
                        else:
                            future.set_result(result)
                elif row.get("method") == "account/login/completed":
                    self.notifications.put_nowait(row.get("params"))
        except (OSError, ValueError, TypeError, asyncio.QueueFull):
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ValueError("Official client connection closed"))
            with contextlib.suppress(asyncio.QueueFull):
                self.notifications.put_nowait(None)

    async def close(self):
        async with self._network:
            await self._close_process()

    async def _close_process(self):
        if self.process is not None:
            if os.name == "posix":
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGTERM)
            elif self.process.returncode is None:
                self.process.terminate()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.process.wait(), 2)
            if os.name == "posix":
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGKILL)
            elif self.process.returncode is None:
                self.process.kill()
            await self.process.wait()
            if self.process.stdin:
                self.process.stdin.close()
        if self.reader:
            self.reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.reader


@dataclass
class _Login:
    id: str
    login_id: str = field(repr=False)
    rpc: CodexRPC = field(repr=False)
    directory: object = field(repr=False)
    authorization_url: str | None = field(default=None, repr=False)
    user_code: str | None = field(default=None, repr=False)
    phase: str = "waiting"
    error: str | None = None
    warning: str | None = None
    authentication_status: dict | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    def public(self):
        return {"id": self.id, "channel": "codex-official", "phase": self.phase,
                "authorization_url": self.authorization_url, "user_code": self.user_code,
                "authentication_status": self.authentication_status, "error": self.error,
                **({"warning": self.warning} if self.warning else {}),
                "generation_verified": False}


class CodexAuth:
    def __init__(self, timeout=300):
        self.timeout = timeout
        self.sessions: dict[str, _Login] = {}
        self.lock = asyncio.Lock()

    async def status(self):
        with tempfile.TemporaryDirectory(prefix="cliweave-codex-status-") as directory:
            rpc = None
            try:
                rpc = CodexRPC(prepare_codex_session("codex-official", directory))
                await rpc.connect()
                return _public_status(await rpc.request("account/read", {"refreshToken": False}))
            except (OSError, ValueError, asyncio.TimeoutError) as exc:
                raise AuthFlowError(409, "Cannot confirm Codex authentication; check the official client installation, version, and native policy") from exc
            finally:
                if rpc:
                    await rpc.close()

    async def start(self, *, device=False, account=None, on_authenticated=None):
        async with self.lock:
            if any(row.phase == "waiting" for row in self.sessions.values()):
                raise AuthFlowError(409, "A Codex sign-in is already in progress; complete or cancel it")
            for old in self.sessions.values():
                if old.task:
                    await old.task
            self.sessions.clear()
            directory = tempfile.TemporaryDirectory(prefix="cliweave-codex-login-")
            rpc = None
            try:
                if account is None:
                    session = prepare_codex_session("codex-official", directory.name)
                else:
                    from .quotas import prepare_account_session
                    if account.provider != "codex" or not account.directory:
                        raise ValueError("Expected a separate Codex profile")
                    session = prepare_account_session(account, directory.name)
                rpc = CodexRPC(session, account)
                await rpc.connect()
                if account is not None:
                    current = await rpc.request("account/read", {"refreshToken": False})
                    if "account" not in current or current["account"] is not None:
                        raise AuthFlowError(409, "Profile is not confirmed empty. Check authentication or add a new profile.")
                kind = "chatgptDeviceCode" if device else "chatgpt"
                result = await rpc.request("account/login/start", {"type": kind}, timeout=30)
                url = result.get("verificationUrl" if device else "authUrl")
                parsed = urlsplit(url) if isinstance(url, str) else None
                login_id, code = result.get("loginId"), result.get("userCode")
                if (result.get("type") != kind or not isinstance(login_id, str) or not login_id
                        or parsed is None or parsed.scheme != "https" or "\\" in url or "@" in parsed.netloc
                        or parsed.hostname not in {"auth.openai.com", "chatgpt.com", "auth0.openai.com"}
                        or parsed.username or parsed.password or parsed.port not in {None, 443}
                        or (device and (not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9-]{4,64}", code)))):
                    raise ValueError("Official client did not provide valid authorization information")
                row = _Login(uuid.uuid4().hex, login_id, rpc, directory, url, code if device else None)
                self.sessions[row.id] = row
                row.task = asyncio.create_task(self._watch(row, on_authenticated))
                return row.public()
            except asyncio.CancelledError:
                if rpc:
                    await rpc.close()
                directory.cleanup()
                raise
            except (OSError, ValueError, asyncio.TimeoutError) as exc:
                if rpc:
                    await rpc.close()
                directory.cleanup()
                if isinstance(exc, AuthFlowError):
                    raise
                raise AuthFlowError(409, "Codex sign-in failed to start; check installation, version and organization policy. No account switch was attempted.") from exc

    def _get(self, session_id):
        if session_id not in self.sessions:
            raise AuthFlowError(404, "Codex sign-in session does not exist or has been cleaned up")
        return self.sessions[session_id]

    def get(self, session_id):
        return self._get(session_id).public()

    async def _wait_login(self, row, on_authenticated):
        while True:
            notice = await row.rpc.notifications.get()
            if row.phase != "waiting":
                return
            if notice is None:
                raise ValueError("Authentication connection ended unexpectedly")
            if isinstance(notice, dict) and notice.get("loginId") == row.login_id:
                if notice.get("success") is not True or notice.get("error") is not None:
                    raise ValueError("Official authentication was unsuccessful")
                status = _public_status(await row.rpc.request("account/read", {"refreshToken": False}))
                if row.phase != "waiting":
                    return
                row.authentication_status = status["authentication_status"]
                row.phase = "authenticated" if status["status"] == "authenticated" else "failed"
                if row.phase == "authenticated" and on_authenticated and row.rpc.account:
                    try:
                        on_authenticated(row.rpc.account)
                    except (sqlite3.Error, OSError, ValueError):
                        row.warning = "Signed in, but policy assignment could not be confirmed. Check account settings."
                if row.phase == "failed":
                    row.error = "Official client did not confirm native ChatGPT authentication"
                return

    async def _watch(self, row, on_authenticated):
        try:
            await asyncio.wait_for(self._wait_login(row, on_authenticated), self.timeout)
        except asyncio.TimeoutError:
            row.phase, row.error = "expired", "Codex sign-in timed out; no automatic retry"
        except asyncio.CancelledError:
            row.phase = "cancelled"
        except (OSError, ValueError):
            if row.phase == "waiting":
                row.phase, row.error = "failed", "Codex sign-in success is unconfirmed; no fallback to other authentication channels"
        finally:
            row.authorization_url = row.user_code = None
            await row.rpc.close()
            row.directory.cleanup()

    async def cancel(self, session_id):
        row = self._get(session_id)
        if row.phase == "waiting":
            row.phase = "cancelled"
            with contextlib.suppress(OSError, ValueError, asyncio.TimeoutError):
                await row.rpc.request("account/login/cancel", {"loginId": row.login_id}, timeout=2)
            # Wake waiters instead of cancelling cleanup tasks, avoiding orphaned app-server processes.
            with contextlib.suppress(asyncio.QueueFull):
                row.rpc.notifications.put_nowait(None)
        if row.task:
            await asyncio.shield(row.task)
        return row.public()

    async def close(self):
        for row in tuple(self.sessions.values()):
            await self.cancel(row.id)
