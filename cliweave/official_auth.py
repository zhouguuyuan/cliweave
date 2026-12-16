"""Browser-managed official CLI sign-in: relay the official flow without implementing OAuth or storing credentials."""
from __future__ import annotations

import asyncio
import errno
import os
import re
import signal
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .native import prepare_session, session_status

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
_URL = re.compile(r"https://[^\s<>\x1b]+(?=[\s<>\x1b])")
_OFFICIAL_HOSTS = {"claude.ai", "claude.com", "console.anthropic.com", "platform.claude.com", "auth.anthropic.com"}


class AuthFlowError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class _Login:
    id: str
    process: asyncio.subprocess.Process
    master: int
    directory: tempfile.TemporaryDirectory = field(repr=False)
    phase: str = "waiting"
    authorization_url: str | None = None
    authentication_status: dict | None = None
    error: str | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    created_at: float = field(default_factory=time.monotonic)

    def public(self) -> dict:
        # Never expose terminal output, user input, personal identity, or native authentication files as API data.
        return {"id": self.id, "phase": self.phase, "authorization_url": self.authorization_url,
                "authentication_status": self.authentication_status,
                "native_exit_code": self.process.returncode, "error": self.error,
                "generation_verified": False}


class OfficialAuth:
    """Allow only one sign-in per native credential directory to prevent concurrent overwrites."""
    def __init__(self, timeout: float = 300):
        self.timeout = timeout
        self.sessions: dict[str, _Login] = {}
        self.lock = asyncio.Lock()

    async def status(self) -> dict:
        with tempfile.TemporaryDirectory(prefix="cliweave-auth-status-") as directory:
            try:
                session = prepare_session("claude-official", directory)
            except ValueError as exc:
                raise AuthFlowError(409, str(exc)) from exc
            result, _ = await asyncio.to_thread(session_status, session)
        return result

    async def start(self) -> dict:
        if os.name != "posix":
            raise AuthFlowError(409, "Browser-managed sign-in requires POSIX PTY; use official sign-in in a local terminal")
        import pty
        import termios

        async with self.lock:
            if any(item.phase == "waiting" for item in self.sessions.values()):
                raise AuthFlowError(409, "An official sign-in is already in progress; complete or cancel it before retrying")
            # Retain only this session; the CLI stores native sign-in results, with no duplicate authentication store in the gateway.
            for previous in self.sessions.values():
                if previous.task:
                    await previous.task
            self.sessions.clear()
            directory = tempfile.TemporaryDirectory(prefix="cliweave-official-login-")
            master = slave = None
            try:
                session = prepare_session("claude-official", directory.name)
                master, slave = pty.openpty()
                attrs = termios.tcgetattr(slave)
                attrs[3] &= ~termios.ECHO
                termios.tcsetattr(slave, termios.TCSANOW, attrs)
                process = await asyncio.create_subprocess_exec(
                    *session.command("auth", "login", "--claudeai"),
                    stdin=slave, stdout=slave, stderr=slave,
                    env=session.environment, cwd=session.cwd, start_new_session=True,
                )
                os.set_blocking(master, False)
            except (OSError, ValueError) as exc:
                if master is not None:
                    os.close(master)
                directory.cleanup()
                raise AuthFlowError(409, "Cannot start official sign-in; check the installed client and native policy") from exc
            finally:
                if slave is not None:
                    os.close(slave)
            login = _Login(uuid.uuid4().hex, process, master, directory)
            self.sessions[login.id] = login
            login.task = asyncio.create_task(self._watch(login))
            return login.public()

    def get(self, session_id: str) -> dict:
        return self._get(session_id).public()

    def _get(self, session_id: str) -> _Login:
        session = self.sessions.get(session_id)
        if session is None:
            raise AuthFlowError(404, "Sign-in session does not exist or was cleaned up; start official sign-in again")
        return session

    def reply(self, session_id: str, reply: object) -> dict:
        session = self._get(session_id)
        if session.phase != "waiting" or session.process.returncode is not None:
            raise AuthFlowError(409, "Official sign-in has ended; input will not be replayed")
        if (not isinstance(reply, str) or not 1 <= len(reply) <= 4096
                or any(ord(c) < 32 or ord(c) == 127 for c in reply)
                or reply.startswith(("sk-", "Bearer "))):
            raise AuthFlowError(422, "Only single-line callback codes from the official page are accepted, not passwords, API keys, or tokens")
        try:
            os.write(session.master, (reply + "\n").encode())
        except OSError as exc:
            raise AuthFlowError(409, "Official client input is closed; check sign-in status") from exc
        return session.public()

    async def _stop(self, session: _Login) -> None:
        # Operate only on the process group created by this start_new_session; retain native exit codes without fabricating zero.
        try:
            os.killpg(session.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(session.process.wait(), 2)
        except TimeoutError:
            pass
        # Leader exit does not prove descendant exit; clean up only the isolated process group owned by this sign-in.
        try:
            os.killpg(session.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await session.process.wait()

    async def cancel(self, session_id: str) -> dict:
        session = self._get(session_id)
        if session.phase == "waiting":
            session.phase = "cancelled"
            await self._stop(session)
        if session.task:
            await session.task
        return session.public()

    async def _watch(self, session: _Login) -> None:
        text = ""
        try:
            while session.process.returncode is None and session.phase == "waiting":
                if time.monotonic() - session.created_at > self.timeout:
                    session.phase, session.error = "expired", "Official sign-in timed out; start again explicitly. No automatic retry"
                    break
                try:
                    block = os.read(session.master, 8192)
                except BlockingIOError:
                    block = b""
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    block = b""
                if block:
                    text = (text + block.decode(errors="replace"))[-32768:]
                    clean = _ANSI.sub("", text)
                    for found in _URL.findall(clean):
                        url = found.rstrip(".,);\"'")
                        parsed = urlsplit(url)
                        if (parsed.hostname in _OFFICIAL_HOSTS and not parsed.username
                                and not parsed.password and parsed.port in {None, 443}
                                and ("oauth" in parsed.path or "authorize" in parsed.path)):
                            session.authorization_url = url
                await asyncio.sleep(0.05)
            await self._stop(session)
            if session.phase == "waiting":
                # Even exit=0 requires official status confirmation; terminal exit does not prove authentication success.
                result, code = await asyncio.to_thread(
                    session_status, prepare_session("claude-official", session.directory.name),
                )
                session.authentication_status = result.get("authentication_status")
                session.phase = "authenticated" if session.process.returncode == 0 and code == 0 else "failed"
                if session.phase == "failed":
                    session.error = "Official sign-in success is unconfirmed; check client and organization policy, then start again"
        except (OSError, ValueError):
            session.phase, session.error = "failed", "Official sign-in failed unexpectedly; no other authentication channel was used"
        finally:
            await self._stop(session)
            os.close(session.master)
            session.directory.cleanup()
            session.authorization_url = None if session.phase != "waiting" else session.authorization_url

    async def close(self) -> None:
        for session in tuple(self.sessions.values()):
            await self.cancel(session.id)
