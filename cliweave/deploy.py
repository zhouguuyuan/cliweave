"""用户级常驻服务、部署自检与远程访问提示；只检查凭据文件是否存在，不读取供应商凭据。"""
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

from . import __version__
from .accounts import identifier, state_home

# 测试可替换为假的 systemd 工具；生产使用 PATH 中的系统命令。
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
    """返回 CliWeave 自有 unit 的标记字段；非自有或不存在时返回 None。"""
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
        raise ValueError("unit 参数不能包含控制字符")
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
    """(可用, 原因)。容器、WSL 和精简 VPS 常无用户管理器，此时使用前台模式。"""
    if not shutil.which(SYSTEMCTL):
        return False, "未找到 systemctl"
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
    """直接请求 loopback；不经过环境代理。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=timeout) as response:
            value = json.loads(response.read(65536))
        if not isinstance(value, dict):
            raise ValueError('健康响应不是对象')
        return {"ok": value.get("status") == "ok" and value.get('app') == 'cliweave', "version": value.get("version"),
                "active_sessions": value.get("active_sessions")}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": type(exc).__name__}


def resolve(instance="default", port=None, home=None):
    """显式参数优先；否则沿用该实例自有 unit 的端口和目录；最后是默认值。"""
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
        rollback = (f"git -C {root} checkout <上一个提交或标签> && {sys.executable} -m pip install -e '{root}[server]' && {restart}")
    elif method == "uv-tool":
        upgrade = f"uv tool upgrade cliweave && {restart}"
        rollback = f"uv tool install --force 'cliweave[server] @ git+{SOURCE}@<上一个标签>' && {restart}"
    else:
        upgrade = f"{sys.executable} -m pip install --upgrade 'cliweave[server] @ git+{SOURCE}' && {restart}"
        rollback = f"{sys.executable} -m pip install --force-reinstall '<上一个 wheel 文件>[server]' && {restart}"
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
        fixes.append(f"{state['unit']} 不是 CliWeave 生成的 unit；确认后用 cliweave service install{flag} --adopt 备份并接管")
    if not state["systemd_user"]:
        fixes.append(f"无 systemd 用户管理器（{state['systemd_detail']}）；使用前台模式 cliweave serve --port {state['port']} 并交给现有进程管理器")
    elif not state["unit_exists"]:
        fixes.append(f"尚未安装常驻服务：cliweave service install{flag}")
    elif state["active"] != "active":
        fixes.append(f"服务未运行：cliweave service start{flag}；原因见 cliweave service logs{flag}")
    if state["owned"] and state["enabled"] not in {"enabled", "unknown"}:
        fixes.append(f"服务未开机启用：systemctl --user enable {state['unit']}")
    if state["owned"] and state["linger"] == "no" and os.environ.get("SSH_CONNECTION"):
        fixes.append(f"注销后服务会停止；需要常驻时显式执行 cliweave service install{flag} --enable-linger")
    if not state["version_match"]:
        fixes.append(f"运行版本 {state['running_version']} 与已安装 {state['installed_version']} 不一致：cliweave service restart{flag}")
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
        raise OSError(f"systemctl --user {' '.join(args)} 失败（exit {code}）：{err or out}")
    return out


def install(instance="default", port=None, home=None, *, model="claude-opus-5-5", timeout=600, max_sessions=4,
            pass_env=(), pass_proxy=False, adopt=False, start=True, enable_linger=False, out=print):
    path = unit_dir() / unit_name(instance)
    current = read_unit(path)
    if path.exists() and current is None and not adopt:
        raise ValueError(f"{path} 已存在且不是 CliWeave 生成的 unit；拒绝覆盖。确认接管时加 --adopt（会先备份）")
    port, home = resolve(instance, port, home)
    if not 1 <= port <= 65535:
        raise ValueError("端口须为1–65535")
    for other in sorted(unit_dir().glob("cliweave*.service")):
        fields = read_unit(other)
        if other != path and fields and fields.get("port") == str(port):
            raise ValueError(f"端口 {port} 已被实例 {fields['instance']}（{other.name}）使用；用 --port 选择其他端口")
        if other != path and fields and Path(fields.get("home", "")) == home:
            raise ValueError(f"状态目录 {home} 已被实例 {fields['instance']} 使用；多实例须用 --home 隔离")
    if port_in_use(port) and not (current and current.get("port") == str(port)):
        raise ValueError(f"127.0.0.1:{port} 已被其他进程占用；用 --port 选择空闲端口或先停止占用者")
    available, reason = systemd_user()
    if not available:
        raise OSError(f"systemd 用户管理器不可用（{reason}）；改用前台模式：cliweave serve --port {port}")
    try:
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401
    except ImportError as exc:
        raise ValueError("缺少服务依赖；安装 'cliweave[server]' 后重试") from exc
    environment = {"PATH": os.environ.get("PATH", "")}
    names = [*pass_env, *(name for name in PROXY_VARS if pass_proxy and name in os.environ)]
    for name in names:
        if name not in os.environ:
            raise ValueError(f"--pass-env {name} 在当前环境中未设置")
        environment[name] = os.environ[name]
    from .accounts import Store
    store = Store(home)
    store.key("client"), store.key("management")
    if path.exists() and current is None:
        backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d%H%M%S')}")
        shutil.copy2(path, backup)
        out(f"已备份原 unit：{backup}")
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
            raise OSError(f"loginctl enable-linger 失败（exit {code}）：{err}；服务已安装但注销后会停止")
    if start:
        deadline = time.monotonic() + 20
        while not health(port)['ok']:
            if time.monotonic() >= deadline:
                raise OSError(f'unit 已安装，但 127.0.0.1:{port} 未通过 CliWeave HTTP 健康检查；查看 cliweave service logs --instance {instance}。未记为服务就绪')
            time.sleep(.2)
    out(f"已写入 {path}（监听 127.0.0.1:{port}，状态目录 {home}，传递环境：{', '.join(environment)}）")
    out("下一步：cliweave doctor" + ("" if instance == "default" else f" --instance {instance}"))
    if os.environ.get("SSH_CONNECTION"):
        out(f"远程访问：在本地电脑运行 {tunnel_command(port)}")
    return 0


def control(action, instance="default"):
    path = unit_dir() / unit_name(instance)
    if read_unit(path) is None:
        raise ValueError(f"{path.name} 不存在或不是 CliWeave 生成的 unit；不操作他人的服务")
    _systemctl(action, path.name)
    return 0


def logs(instance="default", lines=200, follow=False):
    command = [JOURNALCTL, "--user", "-u", unit_name(instance), "-n", str(lines), "--no-pager"]
    try:
        return subprocess.run([*command, *(["-f"] if follow else [])], check=False).returncode
    except FileNotFoundError as exc:
        raise OSError("未找到 journalctl；无 systemd 时请查看前台进程的 stderr") from exc


def uninstall(instance="default", out=print):
    path = unit_dir() / unit_name(instance)
    if not path.exists():
        out(f"{path.name} 未安装")
        return 0
    if read_unit(path) is None:
        raise ValueError(f"{path} 不是 CliWeave 生成的 unit；拒绝删除")
    _, home = resolve(instance)
    _systemctl("disable", "--now", path.name)
    path.unlink()
    _systemctl("daemon-reload")
    out(f"已移除 {path.name}；状态目录 {home} 保留（账号登记、密钥、统计）。确认不再需要时再手动删除。")
    return 0


def _client_version(executable):
    code, out, err = _run([executable, "--version"], timeout=10)
    return (out or err).splitlines()[0] if code == 0 and (out or err) else None


def doctor(instance="default", port=None, home=None):
    """返回 (检查列表, 退出码)。不读取任何密钥或供应商认证文件内容。"""
    checks = []

    def add(name, status, detail, fix=None):
        checks.append({"name": name, "status": status, "detail": detail, **({"fix": fix} if fix else {})})

    add("python", "ok" if sys.version_info >= (3, 11) else "fail", sys.version.split()[0], "需要 Python 3.11+")
    try:
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401
        add("server_deps", "ok", "fastapi/uvicorn 可导入")
    except ImportError:
        add("server_deps", "fail", "缺少服务依赖", "安装 'cliweave[server]'")
    state = service_state(instance, port, home)
    unit_path = (read_unit(unit_dir() / unit_name(instance)) or {}).get("path")
    found = 0
    for client in CLIENTS:
        executable = shutil.which(client)
        if not executable:
            add(f"client:{client}", "warn", "未找到可执行文件", f"按官方文档安装 {client} 并确保在 PATH 中")
            continue
        found += 1
        version = _client_version(executable)
        add(f"client:{client}", "ok" if version else "warn", f"{executable} {version or '版本未知（--version 失败）'}")
        if unit_path is not None and os.path.dirname(executable) not in unit_path.split(":"):
            add(f"service_path:{client}", "warn", "服务 unit 的 PATH 不含该客户端目录",
                f"在能找到 {client} 的终端重新运行 cliweave service install" + ("" if instance == "default" else f" --instance {instance}"))
    if not found:
        checks[-1]["status"] = "fail"
    home_path = Path(state["home"])
    if not home_path.exists():
        add("home", "warn", f"{home_path} 尚未创建", "首次 cliweave serve 或 service install 会创建")
    elif home_path.is_symlink():
        add("home", "fail", f"{home_path} 是符号链接", "使用真实目录")
    else:
        keys = [name for name in ("client.key", "management.key") if (home_path / name).exists()]
        loose = [name for name in keys if (home_path / name).stat().st_mode & 0o077]
        add("home", "fail" if loose else "ok", f"{home_path}；密钥文件 {len(keys)}/2 存在",
            f"chmod 600 {' '.join(str(home_path / n) for n in loose)}" if loose else None)
    if state["health"]["ok"]:
        add("port", "ok", f"127.0.0.1:{state['port']} 上运行 CliWeave {state['running_version']}")
    elif port_in_use(state["port"]):
        add("port", "fail", f"127.0.0.1:{state['port']} 被非 CliWeave 进程占用", "用 --port 选择其他端口")
    else:
        add("port", "warn", f"127.0.0.1:{state['port']} 空闲（服务未运行）", state["fixes"][0] if state["fixes"] else None)
    service_fail = state["unit_exists"] and (not state["owned"] or state["active"] not in {"active", "unknown"})
    add("service", "fail" if service_fail else "ok" if state["active"] == "active" else "warn",
        f"{state['unit']}：存在={state['unit_exists']} 自有={state['owned']} enabled={state['enabled']} active={state['active']} linger={state['linger']}",
        "；".join(state["fixes"]) or None)
    if not state["version_match"]:
        add("version", "warn", f"运行 {state['running_version']} / 已安装 {state['installed_version']}", state["fixes"][-1])
    return {"checks": checks, "service": state}, 1 if any(c["status"] == "fail" for c in checks) else 0


def open_console(instance="default", port=None, home=None, browser=True, out=print):
    port, home = resolve(instance, port, home)
    key_file = home / "management.key"
    if not key_file.exists():
        raise ValueError(f"{key_file} 不存在；先启动服务（cliweave serve 或 cliweave service install）")
    if not health(port)["ok"]:
        raise OSError(f"127.0.0.1:{port} 上没有运行 CliWeave；先运行 cliweave service start 或 cliweave serve --port {port}")
    # 密钥放在 URL fragment：不发往服务器、不进访问日志，页面读取后立即从地址栏移除。
    url = f"http://127.0.0.1:{port}/#key={key_file.read_text(encoding='utf-8').strip()}"
    remote = bool(os.environ.get("SSH_CONNECTION")) or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if browser and not remote:
        import webbrowser
        if webbrowser.open(url):
            out(f"已在浏览器打开 http://127.0.0.1:{port}/")
            return 0
    if remote:
        out(f"无本地图形会话。在本地电脑先运行：{tunnel_command(port)}")
    out(f"然后在本地浏览器打开（含管理密钥，勿分享）：{url}")
    return 0


def add_commands(commands):
    def target(parser, with_port=True):
        parser.add_argument("--instance", default="default", help="实例名；决定 unit 名称，默认 cliweave.service")
        if with_port:
            parser.add_argument("--port", type=int, help=f"默认沿用实例 unit，否则 {DEFAULT_PORT}")
            parser.add_argument("--home", help="状态目录；默认沿用实例 unit，否则 CLIWEAVE_HOME 或 XDG 数据目录")

    service = commands.add_parser("service", help="systemd --user 常驻服务").add_subparsers(dest="action", required=True)
    install_parser = service.add_parser("install", help="写入自有 unit、启用并启动")
    target(install_parser)
    install_parser.add_argument("--model", default="claude-opus-5-5")
    install_parser.add_argument("--timeout", type=float, default=600)
    install_parser.add_argument("--max-sessions", type=int, default=4)
    install_parser.add_argument("--pass-env", action="append", default=[], metavar="NAME", help="把当前环境变量写入 unit；可重复")
    install_parser.add_argument("--pass-proxy", action="store_true", help="传递当前已设置的 HTTP(S)/ALL/NO_PROXY")
    install_parser.add_argument("--adopt", action="store_true", help="备份并接管同名非自有 unit")
    install_parser.add_argument("--no-start", action="store_true")
    install_parser.add_argument("--enable-linger", action="store_true", help="执行 loginctl enable-linger，使注销后仍运行")
    for action in ("start", "stop", "restart", "uninstall"):
        target(service.add_parser(action), with_port=False)
    status = service.add_parser("status")
    target(status)
    status.add_argument("--json", action="store_true")
    log_parser = service.add_parser("logs")
    target(log_parser, with_port=False)
    log_parser.add_argument("-n", "--lines", type=int, default=200)
    log_parser.add_argument("-f", "--follow", action="store_true")
    check = commands.add_parser("doctor", help="检查官方 CLI、端口、状态目录和服务；不读取凭据")
    target(check)
    check.add_argument("--json", action="store_true")
    probe = commands.add_parser("health", help="探测 loopback /health；健康退出 0，否则 1")
    target(probe, with_port=False)
    probe.add_argument("--port", type=int)
    probe.add_argument("--timeout", type=float, default=3)
    tunnel = commands.add_parser("tunnel", help="输出带实际端口的 ssh -L 命令")
    target(tunnel)
    opener = commands.add_parser("open", help="免手填管理密钥打开本机控制台")
    target(opener)
    opener.add_argument("--no-browser", action="store_true", help="只输出 URL")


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
                out(f"{state['unit']}：enabled={state['enabled']} active={state['active']} linger={state['linger']} "
                    f"health={'ok' if state['health']['ok'] else 'down'} 监听={state['listen']} 版本={state['running_version'] or '-'}"
                    f"/{state['installed_version']}")
                for fix in state["fixes"]:
                    out(f"  修复：{fix}")
            return 0 if state["health"]["ok"] and state["active"] in {"active", "unknown"} else 3
        return control(args.action, args.instance)
    if args.command == "doctor":
        report, code = doctor(args.instance, args.port, args.home)
        if args.json:
            out(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            for item in report["checks"]:
                out(f"[{item['status']:4}] {item['name']}: {item['detail']}" + (f"\n       修复：{item['fix']}" if "fix" in item else ""))
        return code
    if args.command == "health":
        port, _ = resolve(args.instance, args.port)
        result = health(port, args.timeout)
        out(json.dumps({"port": port, **result}, ensure_ascii=False))
        return 0 if result["ok"] else 1
    if args.command == "tunnel":
        port, _ = resolve(args.instance, args.port, args.home)
        out(tunnel_command(port))
        out(f"# 然后在本地打开 http://127.0.0.1:{port}/ ；管理密钥用 cliweave open --no-browser 在服务器上获取")
        return 0
    return open_console(args.instance, args.port, args.home, browser=not args.no_browser, out=out)
