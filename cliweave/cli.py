"""Standalone native connection and loopback Messages service entry points."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import DEFAULT_MAX_SESSIONS, SESSION_LIMIT, __version__
from .native import CHANNELS, prepare_session, replace_with_native, session_status


_WORDMARK = r"""                  ___
    ╲  ╱     ____/ (_)      _____  ____ __   _____
  ───╳───   / __/ / / | /| / / _ \/ __  / | / / _ \
    ╱  ╲   / /_/ / /| |/ |/ /  __/ /_/ /| |/ /  __/
  ──    ── \__/_/_/ |__/|__/\___/\__,_/ |___/\___/"""


def _show_wordmark():
    """Decorate interactive help only. Pipes and narrow terminals keep plain help."""
    import os
    import shutil

    if not sys.stdout.isatty() or shutil.get_terminal_size().columns < 53:
        return
    try:
        _WORDMARK.encode(sys.stdout.encoding or "ascii")
    except UnicodeEncodeError:
        return
    term = os.environ.get("TERM", "")
    if "NO_COLOR" not in os.environ and "256color" in term:
        print("\033[38;5;109m" + _WORDMARK + "\033[0m\n")
    else:
        print(_WORDMARK + "\n")


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["--help"], ["-h"]):
        _show_wordmark()
    parser = argparse.ArgumentParser(prog="cliweave", description="Official CLIs own authentication; callers own tools and approvals")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    connect = commands.add_parser("connect", help="Hand the terminal to an unmodified native CLI")
    connect.add_argument("--channel", choices=tuple(CHANNELS), default="claude-official")
    connect.add_argument("--cwd", default=str(Path.cwd()))
    connect.add_argument("--model")
    connect.add_argument("--status", action="store_true")
    connect.add_argument("--login", action="store_true")
    connect.add_argument("--print", dest="print_mode", action="store_true")
    connect.add_argument("--prompt")
    connect.add_argument("--resume")
    serve = commands.add_parser("serve", help="Serve a local Anthropic Messages upstream for compatible gateways")
    serve.add_argument("--host", choices=("127.0.0.1", "::1"), default="127.0.0.1")
    serve.add_argument("--port", type=int, default=47321)
    serve.add_argument("--model", default="claude-opus-5-5")
    serve.add_argument("--timeout", type=float, default=600)
    serve.add_argument("--max-sessions", type=int, default=DEFAULT_MAX_SESSIONS)
    serve.add_argument("--home", help="Directory for account registrations, routes, and private gateway keys")
    from .account_cli import add_commands
    add_commands(commands)
    from . import deploy
    deploy.add_commands(commands)
    from . import plugin_cli
    plugin_cli.add_commands(commands)
    args = parser.parse_args(arguments)
    try:
        if args.command == 'plugin':
            print(json.dumps(plugin_cli.run(args), ensure_ascii=False, indent=2))
            return 0
        if args.command in {"account", "route", "front"}:
            from .account_cli import run
            return run(args)
        if args.command in {"service", "doctor", "health", "tunnel", "open"}:
            return deploy.run(args)
        if args.command == "serve":
            if not 1 <= args.port <= 65535 or not 1 <= args.timeout <= 3600 or not 1 <= args.max_sessions <= SESSION_LIMIT:
                parser.error(f"Port must be 1–65535, timeout 1–3600 seconds, and session limit 1–{SESSION_LIMIT}")
            # A missing client must not prevent other configured backends from starting.
            from .accounts import Store
            store = Store(args.home)
            if not store.accounts():
                import shutil
                for provider, executable in (("claude", "claude"), ("codex", "codex"), ("agy", "agy")):
                    if shutil.which(executable):
                        store.add_account("local-" + provider, provider)
                if shutil.which("claude"):
                    store.route("claude-official", "local-claude", args.model)
            client_key, management_key = store.key("client"), store.key("management")
            try:
                import uvicorn

                from .server import create_app
            except ImportError:
                parser.error("Missing server dependencies; run pip install 'cliweave[server]' or install '.[server]' from source")
            print(f"Inference key file:{store.home / 'client.key'}; management key file:{store.home / 'management.key'}", file=sys.stderr)
            app = create_app(model=args.model, timeout=args.timeout, max_sessions=args.max_sessions,
                             store=store, api_key=client_key, management_key=management_key)
            app.state.listen = (args.host, args.port)
            # Uvicorn handles SIGINT/SIGTERM: stop accepting requests, clean up native process groups in lifespan, then exit 0; startup failures such as occupied ports exit 1.
            server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, access_log=False))
            server.run()
            return 0 if server.started else 1
        if args.login and (args.status or args.print_mode or args.prompt is not None or args.resume is not None):
            parser.error("--login cannot be combined with status, inference, or continuation arguments")
        session = prepare_session(args.channel, args.cwd, args.model)
        if args.status:
            result, code = session_status(session)
            print(json.dumps(result, ensure_ascii=False))
            return code
        if not args.login and args.channel in {"claude-official", "codex-official"}:
            status, code = session_status(session)
            if code:
                print(json.dumps(status, ensure_ascii=False), file=sys.stderr)
                return code
        replace_with_native(session, login=args.login, print_mode=args.print_mode,
                            prompt=args.prompt, resume=args.resume)
        return 0
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
