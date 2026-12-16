"""Native Codex connection binding; preserves authentication files, permissions, rules, and shared configuration."""
from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class CodexSession:
    channel: str
    cwd: str
    model: str | None
    executable: str
    environment: dict[str, str] = field(repr=False)
    overrides: tuple[str, ...] = ()
    target_id: str | None = None

    def command(self, *arguments: str) -> list[str]:
        options = [part for value in self.overrides for part in ("-c", value)]
        return [self.executable, *options, *arguments]


def prepare_codex_session(channel: str, cwd: str, model: str | None = None) -> CodexSession:
    if channel == "codex-gateway":
        raise ValueError("codex-gateway is an Orchestra API binding; CliWeave supports only native Codex channels")
    if channel not in {"codex-official", "codex-native"}:
        raise ValueError("Unknown Codex channel")
    workspace = Path(cwd).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("--cwd must point to an existing project directory")
    executable = shutil.which("codex")
    if executable is None:
        raise ValueError("Official Codex CLI not found; install it and ensure codex is on PATH")
    if model is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", model):
        raise ValueError("Codex model must be a safe identifier without whitespace or command arguments")
    environment = dict(os.environ)
    overrides = ()
    if channel == "codex-official":
        # Top-level overrides preserve native permissions and managed requirements; do not use ignore-user-config/rules.
        # The client reads and refreshes native Codex ChatGPT sign-in; never convert it to a generic API.
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL"):
            environment.pop(key, None)
        binding = {
            "model_provider": "openai",
            "openai_base_url": "https://chatgpt.com/backend-api/codex",
            "chatgpt_base_url": "https://chatgpt.com/backend-api/",
            "forced_login_method": "chatgpt",
            # openai is a reserved built-in provider in newer clients; do not create a custom table with the same name.
        }
        overrides = tuple(f"{key}={json.dumps(value)}" for key, value in binding.items())
    return CodexSession(channel, str(workspace), model, executable, environment, overrides)


def codex_arguments(session: CodexSession, *, login: bool = False, print_mode: bool = False,
                    prompt: str | None = None, resume: str | None = None) -> list[str]:
    if login:
        if session.channel != "codex-official":
            raise ValueError("Use the sign-in entry point of the native configured connection; authentication methods will not be replaced")
        return ["login", "--device-auth"]
    if resume is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", resume):
        raise ValueError("--resume requires an explicit native session ID")
    args = ["exec"] if print_mode else []
    if resume:
        args += ["resume", resume]
    if session.model:
        args += ["--model", session.model]
    if print_mode:
        args += ["--json"]
        if not resume:
            args += ["--ephemeral"]
    if prompt is not None:
        args += ["--", prompt]
    return args
