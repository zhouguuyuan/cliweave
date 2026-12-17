"""User-level persistent service, deployment diagnostics, and remote access; checks credential-file existence only and never reads provider credentials."""
from __future__ import annotations

import getpass
import json
import os
import shutil
import shlex
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import DEFAULT_MAX_SESSIONS, SESSION_LIMIT, __version__
from .accounts import identifier, state_home

# Tests may substitute fake systemd tools; production uses system commands from PATH.
SYSTEMCTL, JOURNALCTL, LOGINCTL = "systemctl", "journalctl", "loginctl"
DEFAULT_PORT = 47321
MARKER = "X-CliWeave-Instance"
PROXY_VARS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy")
CLIENTS = ("claude", "codex", "agy")
SOURCE = "https://github.com/zhouguuyuan/cliweave"


def unit_name(instance):
    identifier(instance)
    return "cliweave.service" if instance == "default" else f"cliweave-{instance}.service"


def unit_dir():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"


def read_unit(path):
    """Return marker fields for a CliWeave-owned unit, or None if absent or not owned."""
    if Path(path).is_symlink():
        return None
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    fields = {}
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.startswith("X-CliWeave-"):
            fields[key[len("X-CliWeave-"):].lower()] = value
        elif key == "Environment" and value.startswith('"PATH='):
            fields["path"] = value[len('"PATH='):-1]
    return fields if "instance" in fields else None


def _quote(value):
    value = str(value)
    if any(ord(c) < 32 for c in value):
        raise ValueError("unit argument cannot contain control characters")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def render_unit(instance, port, home, *, model, timeout, max_sessions, environment):
    command = [sys.executable, "-m", "cliweave", "serve", "--host", "127.0.0.1", "--port", str(port),
               "--home", str(home), "--model", model, "--timeout", str(timeout), "--max-sessions", str(max_sessions)]
    env = {**environment, "CLIWEAVE_INSTANCE": instance, "PYTHONUNBUFFERED": "1"}
    lines = ["[Unit]", f"Description=CliWeave native CLI bridge ({instance})", f"Documentation={SOURCE}",
             f"{MARKER}={instance}", f"X-CliWeave-Port={port}", f"X-CliWeave-Home={home}", "",
             "[Service]", "Type=simple", "ExecStart=" + " ".join(_quote(part).replace("$", "$$") for part in command)]
    lines += [f"Environment={_quote(f'{key}={value}')}" for key, value in env.items()]
    lines += ["Restart=on-failure", "RestartSec=5", "KillSignal=SIGTERM", "TimeoutStopSec=30", "UMask=0077", "",
              "[Install]", "WantedBy=default.target", ""]
    return "\n".join(lines)


def _run(command, timeout=15):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", type(exc).__name__
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def systemd_user():
    """(available, reason). Containers, WSL, and minimal VPSs often lack a user manager; use foreground mode."""
    if not shutil.which(SYSTEMCTL):
        return False, "systemctl not found"
    code, out, err = _run([SYSTEMCTL, "--user", "is-system-running"])
    if out in {"running", "degraded", "starting", "initializing", "maintenance"}:
        return True, out
    return False, err or out or f"exit {code}"


def linger():
    if not shutil.which(LOGINCTL):
        return "unknown"
    code, out, _ = _run([LOGINCTL, "show-user", getpass.getuser(), "-p", "Linger", "--value"])
    return out if code == 0 and out in {"yes", "no"} else "unknown"


def port_in_use(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def health(port, timeout=3.0):
    """Request loopback directly, bypassing environment proxies."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=timeout) as response:
            value = json.loads(response.read(65536))
        if not isinstance(value, dict):
            raise ValueError('health response is not an object')
        return {"ok": value.get("status") == "ok" and value.get('app') == 'cliweave', "version": value.get("version"),
                "active_sessions": value.get("active_sessions")}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": type(exc).__name__}


def resolve(instance="default", port=None, home=None):
    """Explicit arguments take precedence, then the instance-owned unit’s port and directory, then defaults."""
    fields = read_unit(unit_dir() / unit_name(instance)) or {}
    port = port or int(fields.get("port") or DEFAULT_PORT)
    home = Path(home or fields.get("home") or state_home()).expanduser().absolute()
    return port, home


def install_method():
    root = Path(__file__).resolve().parent.parent
    if (root / ".git").exists() and (root / "pyproject.toml").exists():
        return "source", root
    if "/uv/tools/" in sys.prefix.replace("\\", "/"):
        return "uv-tool", None
    return "pip", None


def commands(instance, port, home=None):
    flag = "" if instance == "default" else f" --instance {instance}"
    method, root = install_method()
    restart = f"cliweave service restart{flag}"
    if method == "source":
        upgrade = f"git -C {root} pull --ff-only && {sys.executable} -m pip install -e '{root}[server]' && {restart}"
        rollback = (f"git -C {root} checkout <previous-commit-or-tag> && {sys.executable} -m pip install -e '{root}[server]' && {restart}")
    elif method == "uv-tool":
        upgrade = f"uv tool upgrade cliweave && {restart}"
        rollback = f"uv tool install --force 'cliweave[server] @ git+{SOURCE}@<previous-tag>' && {restart}"
    else:
        upgrade = f"{sys.executable} -m pip install --upgrade 'cliweave[server] @ git+{SOURCE}' && {restart}"
        rollback = f"{sys.executable} -m pip install --force-reinstall '<previous-wheel-file>[server]' && {restart}"
    return {"install_method": method, "upgrade": upgrade, "rollback": rollback, "restart": restart,
            "status": f"cliweave service status{flag} --json", "logs": f"cliweave service logs{flag}",
            "doctor": f"cliweave doctor{flag}", "open": f"cliweave open{flag}",
            "tunnel": tunnel_command(port), "uninstall": f"cliweave service uninstall{flag}",
            "foreground": f"cliweave serve --port {port}" + (f" --home {shlex.quote(str(home))}" if home else ''), "health": f"cliweave health --port {port}"}


def tunnel_command(port):
    return f"ssh -N -L {port}:127.0.0.1:{port} {getpass.getuser()}@{socket.gethostname()}"


def service_state(instance="default", port=None, home=None):
    path = unit_dir() / unit_name(instance)
    fields = read_unit(path)
    port, home = resolve(instance, port, home)
    available, reason = systemd_user()
    state = {"instance": instance, "unit": path.name, "unit_path": str(path), "unit_exists": path.exists(),
             "owned": fields is not None, "port": port, "home": str(home), "listen": f"127.0.0.1:{port}",
             "exposure": "loopback", "systemd_user": available, "systemd_detail": reason,
             "enabled": "unknown", "active": "unknown", "linger": linger(),
             "installed_version": __version__, "running_version": None, "health": health(port),
             "under_systemd": bool(os.environ.get("INVOCATION_ID")) and os.environ.get("CLIWEAVE_INSTANCE") == instance}
    if available and path.exists():
        state["enabled"] = _run([SYSTEMCTL, "--user", "is-enabled", path.name])[1] or "unknown"
        state["active"] = _run([SYSTEMCTL, "--user", "is-active", path.name])[1] or "unknown"
    state["running_version"] = state["health"].get("version")
    state["version_match"] = state["running_version"] in {None, __version__}
    state["fixes"] = _fixes(state)
    return state


def _fixes(state):
    flag = "" if state["instance"] == "default" else f" --instance {state['instance']}"
    fixes = []
    if state["unit_exists"] and not state["owned"]:
        fixes.append(f"{state['unit']} is not a CliWeave-generated unit; confirm with cliweave service install{flag} --adopt to back up and adopt")
    if not state["systemd_user"]:
        fixes.append(f"No systemd user manager ({state['systemd_detail']}); use foreground mode cliweave serve --port {state['port']} and run it under an existing process manager")
    elif not state["unit_exists"]:
        fixes.append(f"Persistent service is not installed:cliweave service install{flag}")
    elif state["active"] != "active":
        fixes.append(f"Service is not running:cliweave service start{flag};; see cliweave service logs{flag}")
    if state["owned"] and state["enabled"] not in {"enabled", "unknown"}:
        fixes.append(f"Service is not enabled at boot:systemctl --user enable {state['unit']}")
    if state["owned"] and state["linger"] == "no" and os.environ.get("SSH_CONNECTION"):
        fixes.append(f"Service stops at logout; explicitly enable persistence with cliweave service install{flag} --enable-linger")
    if not state["version_match"]:
        fixes.append(f"Running version {state['running_version']} differs from installed {state['installed_version']};cliweave service restart{flag}")
    return fixes


def _write_unit(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.chmod(0o644)
    temporary.replace(path)


def _systemctl(*args):
    code, out, err = _run([SYSTEMCTL, "--user", *args], timeout=60)
    if code:
        raise OSError(f"systemctl --user {' '.join(args)} failed (exit {code}):{err or out}")
    return out


def install(instance="default", port=None, home=None, *, model="claude-opus-5-5", timeout=600, max_sessions=DEFAULT_MAX_SESSIONS,
            pass_env=(), pass_proxy=False, adopt=False, start=True, enable_linger=False, out=print):
    if type(max_sessions) is not int or not 1 <= max_sessions <= SESSION_LIMIT:
        raise ValueError(f"Session limit must be 1–{SESSION_LIMIT}")
    path = unit_dir() / unit_name(instance)
    current = read_unit(path)
    if path.exists() and current is None and not adopt:
        raise ValueError(f"{path} already exists and is not a CliWeave-generated unit; refusing to overwrite. Use --adopt to back up and take over")
    port, home = resolve(instance, port, home)
    if not 1 <= port <= 65535:
        raise ValueError("Port must be 1–65535")
    for other in sorted(unit_dir().glob("cliweave*.service")):
        fields = read_unit(other)
        if other != path and fields and fields.get("port") == str(port):
            raise ValueError(f"Port {port} is already used by instance {fields['instance']} ({other.name}); use --port to select another port")
        if other != path and fields and Path(fields.get("home", "")) == home:
            raise ValueError(f"State directory {home} is already used by instance {fields['instance']}; use --home for isolation")
    if port_in_use(port) and not (current and current.get("port") == str(port)):
        raise ValueError(f"127.0.0.1:{port} is occupied by another process; use --port to choose a free port or stop the process")
    available, reason = systemd_user()
    if not available:
        raise OSError(f"Systemd user manager unavailable ({reason}); use foreground mode: cliweave serve --port {port}")
    try:
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401
    except ImportError as exc:
        raise ValueError("Missing server dependencies; install 'cliweave[server]' and try again") from exc
    environment = {"PATH": os.environ.get("PATH", "")}
    names = [*pass_env, *(name for name in PROXY_VARS if pass_proxy and name in os.environ)]
    for name in names:
        if name not in os.environ:
            raise ValueError(f"--pass-env {name} is not set in the current environment")
        environment[name] = os.environ[name]
    from .accounts import Store
    store = Store(home)
    store.key("client"), store.key("management")
    if path.exists() and current is None:
        backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d%H%M%S')}")
        shutil.copy2(path, backup)
        out(f"Backed up existing unit:{backup}")
    _write_unit(path, render_unit(instance, port, home, model=model, timeout=timeout,
                                  max_sessions=max_sessions, environment=environment))
    _systemctl("daemon-reload")
    if start:
        _systemctl("enable", "--now", path.name)
        if current:
            _systemctl("restart", path.name)
    else:
        _systemctl("enable", path.name)
    if enable_linger:
        code, _, err = _run([LOGINCTL, "enable-linger", getpass.getuser()])
        if code:
            raise OSError(f"loginctl enable-linger failed (exit {code}):{err}; the service is installed but will stop at logout")
    if start:
        deadline = time.monotonic() + 20
        while not health(port)['ok']:
            if time.monotonic() >= deadline:
                raise OSError(f'Unit is installed, but 127.0.0.1:{port} failed the CliWeave HTTP health check; see cliweave service logs --instance {instance}. Service was not marked ready')
            time.sleep(.2)
    out(f"Wrote {path} (listening 127.0.0.1:{port}; state directory {home}; passed environment: {', '.join(environment)})")
    out("Next: cliweave doctor" + ("" if instance == "default" else f" --instance {instance}"))
    if os.environ.get("SSH_CONNECTION"):
        out(f"Remote access: run on your local computer {tunnel_command(port)}")
    return 0


def control(action, instance="default"):
    path = unit_dir() / unit_name(instance)
    if read_unit(path) is None:
        raise ValueError(f"{path.name} does not exist or is not a CliWeave-generated unit; leaving other services untouched")
    _systemctl(action, path.name)
    return 0


def logs(instance="default", lines=200, follow=False):
    command = [JOURNALCTL, "--user", "-u", unit_name(instance), "-n", str(lines), "--no-pager"]
    try:
        return subprocess.run([*command, *(["-f"] if follow else [])], check=False).returncode
    except FileNotFoundError as exc:
        raise OSError("journalctl not found; without systemd, check the foreground process stderr") from exc


def uninstall(instance="default", out=print):
    path = unit_dir() / unit_name(instance)
    if not path.exists():
        out(f"{path.name} not installed")
        return 0
    if read_unit(path) is None:
        raise ValueError(f"{path} is not a CliWeave-generated unit; refusing to remove")
    _, home = resolve(instance)
    _systemctl("disable", "--now", path.name)
    path.unlink()
    _systemctl("daemon-reload")
    out(f"Removed {path.name}; state directory {home} is retained (account registrations, keys, and usage). Delete it manually only if no longer needed.")
    return 0


def _client_version(executable):
    code, out, err = _run([executable, "--version"], timeout=10)
    return (out or err).splitlines()[0] if code == 0 and (out or err) else None


def doctor(instance="default", port=None, home=None):
    """Return (checks, exit code). Never read key or provider credential file contents."""
    checks = []

    def add(name, status, detail, fix=None):
        checks.append({"name": name, "status": status, "detail": detail, **({"fix": fix} if fix else {})})

    add("python", "ok" if sys.version_info >= (3, 11) else "fail", sys.version.split()[0], "Requires Python 3.11+")
    try:
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401
        add("server_deps", "ok", "fastapi/uvicorn available for import")
    except ImportError:
        add("server_deps", "fail", "Missing server dependencies", "Install 'cliweave[server]'")
    state = service_state(instance, port, home)
    unit_path = (read_unit(unit_dir() / unit_name(instance)) or {}).get("path")
    found = 0
    for client in CLIENTS:
        executable = shutil.which(client)
        if not executable:
            add(f"client:{client}", "warn", "executable not found", f"Install from the official documentation: {client} and ensure it is on PATH")
            continue
        found += 1
        version = _client_version(executable)
        add(f"client:{client}", "ok" if version else "warn", f"{executable} {version or 'version unknown (--version failed)'}")
        if unit_path is not None and os.path.dirname(executable) not in unit_path.split(":"):
            add(f"service_path:{client}", "warn", "Service unit PATH does not include this client directory",
                f"From a shell where {client} is available, rerun cliweave service install" + ("" if instance == "default" else f" --instance {instance}"))
    if not found:
        checks[-1]["status"] = "fail"
    home_path = Path(state["home"])
    if not home_path.exists():
        add("home", "warn", f"{home_path} not created yet", "The first cliweave serve or service install will create it")
    elif home_path.is_symlink():
        add("home", "fail", f"{home_path} is a symbolic link", "Use a real directory")
    else:
        keys = [name for name in ("client.key", "management.key") if (home_path / name).exists()]
        loose = [name for name in keys if (home_path / name).stat().st_mode & 0o077]
        add("home", "fail" if loose else "ok", f"{home_path}; key files {len(keys)}/2 present",
            f"chmod 600 {' '.join(str(home_path / n) for n in loose)}" if loose else None)
    if state["health"]["ok"]:
        add("port", "ok", f"127.0.0.1:{state['port']} is running CliWeave {state['running_version']}")
    elif port_in_use(state["port"]):
        add("port", "fail", f"127.0.0.1:{state['port']} is occupied by a non-CliWeave process", "Use --port to select another port")
    else:
        add("port", "warn", f"127.0.0.1:{state['port']} is free (service is not running)", state["fixes"][0] if state["fixes"] else None)
    service_fail = state["unit_exists"] and (not state["owned"] or state["active"] not in {"active", "unknown"})
    add("service", "fail" if service_fail else "ok" if state["active"] == "active" else "warn",
        f"{state['unit']}:present={state['unit_exists']} owned={state['owned']} enabled={state['enabled']} active={state['active']} linger={state['linger']}",
        ";".join(state["fixes"]) or None)
    if not state["version_match"]:
        add("version", "warn", f"Running {state['running_version']} / installed {state['installed_version']}", state["fixes"][-1])
    return {"checks": checks, "service": state}, 1 if any(c["status"] == "fail" for c in checks) else 0


def open_console(instance="default", port=None, home=None, browser=True, out=print):
    port, home = resolve(instance, port, home)
    key_file = home / "management.key"
    if not key_file.exists():
        raise ValueError(f"{key_file} does not exist; start the service first (cliweave serve or cliweave service install)")
    if not health(port)["ok"]:
        raise OSError(f"127.0.0.1:{port}  is not running CliWeave; run cliweave service start or cliweave serve --port {port}")
    # The key stays in the URL fragment: it is not sent to the server or included in access logs, and the page removes it from the address bar immediately.
    url = f"http://127.0.0.1:{port}/#key={key_file.read_text(encoding='utf-8').strip()}"
    remote = bool(os.environ.get("SSH_CONNECTION")) or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if browser and not remote:
        import webbrowser
        if webbrowser.open(url):
            out(f"Opened in browser http://127.0.0.1:{port}/")
            return 0
    if remote:
        out(f"No local graphical session. Run this on your local computer: {tunnel_command(port)}")
    out(f"Then open this URL in a local browser (contains the management key; do not share):{url}")
    return 0


def add_commands(commands):
    def target(parser, with_port=True):
        parser.add_argument("--instance", default="default", help="Instance name; determines unit name, default cliweave.service")
        if with_port:
            parser.add_argument("--port", type=int, help=f"Defaults to the instance unit, otherwise {DEFAULT_PORT}")
            parser.add_argument("--home", help="State directory;Defaults to the instance unit, otherwise CLIWEAVE_HOME or the XDG data directory")

    service = commands.add_parser("service", help="Persistent systemd --user service").add_subparsers(dest="action", required=True)
    install_parser = service.add_parser("install", help="Write owned unit, enable, and start")
    target(install_parser)
    install_parser.add_argument("--model", default="claude-opus-5-5")
    install_parser.add_argument("--timeout", type=float, default=600)
    install_parser.add_argument("--max-sessions", type=int, default=DEFAULT_MAX_SESSIONS)
    install_parser.add_argument("--pass-env", action="append", default=[], metavar="NAME", help="Pass an environment variable to the unit; repeatable")
    install_parser.add_argument("--pass-proxy", action="store_true", help="Pass currently set HTTP(S)/ALL/NO_PROXY")
    install_parser.add_argument("--adopt", action="store_true", help="Back up and adopt a same-name unowned unit")
    install_parser.add_argument("--no-start", action="store_true")
    install_parser.add_argument("--enable-linger", action="store_true", help="Run loginctl enable-linger to keep running after logout")
    for action in ("start", "stop", "restart", "uninstall"):
        target(service.add_parser(action), with_port=False)
    status = service.add_parser("status")
    target(status)
    status.add_argument("--json", action="store_true")
    log_parser = service.add_parser("logs")
    target(log_parser, with_port=False)
    log_parser.add_argument("-n", "--lines", type=int, default=200)
    log_parser.add_argument("-f", "--follow", action="store_true")
    check = commands.add_parser("doctor", help="Check official CLIs, port, state directory, and service; credentials are not read")
    target(check)
    check.add_argument("--json", action="store_true")
    probe = commands.add_parser("health", help="Probe loopback /health; exit 0 if healthy, otherwise 1")
    target(probe, with_port=False)
    probe.add_argument("--port", type=int)
    probe.add_argument("--timeout", type=float, default=3)
    tunnel = commands.add_parser("tunnel", help="Print an ssh -L command using the active port")
    target(tunnel)
    opener = commands.add_parser("open", help="Open the local console without entering the management key manually")
    target(opener)
    opener.add_argument("--no-browser", action="store_true", help="Print the URL only")


def run(args, out=print):
    if args.command == "service":
        if args.action == "install":
            return install(args.instance, args.port, args.home, model=args.model, timeout=args.timeout,
                           max_sessions=args.max_sessions, pass_env=args.pass_env, pass_proxy=args.pass_proxy,
                           adopt=args.adopt, start=not args.no_start, enable_linger=args.enable_linger, out=out)
        if args.action == "uninstall":
            return uninstall(args.instance, out=out)
        if args.action == "logs":
            return logs(args.instance, args.lines, args.follow)
        if args.action == "status":
            state = service_state(args.instance, args.port, args.home)
            if args.json:
                out(json.dumps(state, ensure_ascii=False, indent=2))
            else:
                out(f"{state['unit']}:enabled={state['enabled']} active={state['active']} linger={state['linger']} "
                    f"health={'ok' if state['health']['ok'] else 'down'} listen={state['listen']} version={state['running_version'] or '-'}"
                    f"/{state['installed_version']}")
                for fix in state["fixes"]:
                    out(f"  Fix: {fix}")
            return 0 if state["health"]["ok"] and state["active"] in {"active", "unknown"} else 3
        return control(args.action, args.instance)
    if args.command == "doctor":
        report, code = doctor(args.instance, args.port, args.home)
        if args.json:
            out(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            for item in report["checks"]:
                out(f"[{item['status']:4}] {item['name']}: {item['detail']}" + (f"\n       Fix: {item['fix']}" if "fix" in item else ""))
        return code
    if args.command == "health":
        port, _ = resolve(args.instance, args.port)
        result = health(port, args.timeout)
        out(json.dumps({"port": port, **result}, ensure_ascii=False))
        return 0 if result["ok"] else 1
    if args.command == "tunnel":
        port, _ = resolve(args.instance, args.port, args.home)
        out(tunnel_command(port))
        out(f"# Then open locally http://127.0.0.1:{port}/ ; retrieve the management key on the server with cliweave open --no-browser")
        return 0
    return open_console(args.instance, args.port, args.home, browser=not args.no_browser, out=out)
