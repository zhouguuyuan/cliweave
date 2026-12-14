"""Native Gemini CLI connection; the client retains authentication, configuration, permissions, and session records."""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path


def prepare_gemini_session(cwd: str, model: str | None = None):
    from .native import SuperSession

    workspace = Path(cwd).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("--cwd must point to an existing project directory")
    if model is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/\[\]-]{0,127}", model):
        raise ValueError("--model requires a model identifier without options or whitespace")
    executable = shutil.which("gemini")
    if executable is None:
        raise ValueError("Gemini CLI not found; install the official client separately and ensure gemini is on PATH")
    return SuperSession("gemini-native", str(workspace), model or "", executable, {}, dict(os.environ))


def gemini_arguments(session, *, login: bool = False, print_mode: bool = False,
                     prompt: str | None = None, resume: str | None = None) -> list[str]:
    if login:
        raise ValueError("Gemini authentication uses native CLI sign-in; no separate browser authentication protocol or simulated sign-in API is provided")
    arguments = ["--model", session.model] if session.model else []
    if resume is not None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", resume):
            raise ValueError("--resume requires a native session ID, index, or latest")
        arguments.append("--resume=" + resume)
    if print_mode:
        arguments += ["--output-format", "json"]
    if prompt is not None:
        arguments.append(("--prompt=" if print_mode else "--prompt-interactive=") + prompt)
    # PIPE stdin selects native non-TTY mode for headless tasks; keep task text out of argv.
    return arguments
