"""常驻服务与部署自检：使用假的 systemctl/loginctl，不触碰真实用户管理器。"""
import json
import os
import socket
import stat
from types import SimpleNamespace

import pytest

from cliweave import __version__, cli, deploy

FAKE = """#!/bin/sh
echo "$*" >> "{log}"
case "$*" in
  *is-system-running*) echo running ;;
  *is-enabled*) echo enabled ;;
  *is-active*) echo active ;;
  *show-user*) echo no ;;
esac
exit 0
"""


@pytest.fixture
def fake(tmp_path, monkeypatch):
    log = tmp_path / "calls.log"
    tool = tmp_path / "fake-systemd"
    tool.write_text(FAKE.format(log=log))
    tool.chmod(0o755)
    monkeypatch.setattr(deploy, "SYSTEMCTL", str(tool))
    monkeypatch.setattr(deploy, "LOGINCTL", str(tool))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setattr(deploy, "health", lambda port, timeout=3: {"ok": True, "version": __version__})
    return SimpleNamespace(log=log, units=tmp_path / "config/systemd/user", tmp=tmp_path)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def calls(fake):
    return fake.log.read_text().splitlines() if fake.log.exists() else []


def test_install_writes_owned_unit_with_explicit_environment(fake, monkeypatch):
    monkeypatch.setenv("PATH", "/opt/native/bin:" + os.environ["PATH"])
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    port, home = free_port(), fake.tmp / "home"
    assert cli.main(["service", "install", "--port", str(port), "--home", str(home), "--pass-proxy"]) == 0
    text = (fake.units / "cliweave.service").read_text()
    assert "X-CliWeave-Instance=default" in text and f"--port\" \"{port}\"" in text
    assert '"--host" "127.0.0.1"' in text and "0.0.0.0" not in text
    assert 'Environment="PATH=/opt/native/bin:' in text and 'Environment="HTTPS_PROXY=http://127.0.0.1:7890"' in text
    assert "HTTP_PROXY=" not in text
    assert stat.S_IMODE((home / "management.key").stat().st_mode) == 0o600
    assert "--user daemon-reload" in calls(fake) and "--user enable --now cliweave.service" in calls(fake)
    assert not any("enable-linger" in c for c in calls(fake))
    assert deploy.resolve("default") == (port, home)


def test_proxy_is_not_passed_without_explicit_choice(fake, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    deploy.install(port=free_port(), home=fake.tmp / "home", out=lambda *_: None)
    assert "PROXY" not in (fake.units / "cliweave.service").read_text()
    with pytest.raises(ValueError, match="is not set in the current environment"):
        deploy.install(port=free_port(), home=fake.tmp / "home", pass_env=["CLIWEAVE_MISSING_VAR"], out=lambda *_: None)


def test_foreign_unit_rejected_and_adopt_backs_up(fake):
    fake.units.mkdir(parents=True)
    foreign = fake.units / "cliweave.service"
    foreign.write_text("[Service]\nExecStart=/usr/bin/someone-else\n")
    assert cli.main(["service", "install", "--port", str(free_port()), "--home", str(fake.tmp / "h")]) == 2
    assert foreign.read_text().endswith("someone-else\n") and not calls(fake)[1:]
    assert cli.main(["service", "stop"]) == 2 and cli.main(["service", "uninstall"]) == 2
    assert foreign.exists()
    assert cli.main(["service", "install", "--adopt", "--port", str(free_port()), "--home", str(fake.tmp / "h")]) == 0
    backups = list(fake.units.glob("cliweave.service.bak-*"))
    assert len(backups) == 1 and "someone-else" in backups[0].read_text()
    assert deploy.read_unit(foreign)["instance"] == "default"


def test_multi_instance_isolation(fake):
    port = free_port()
    deploy.install(port=port, home=fake.tmp / "a", out=lambda *_: None)
    with pytest.raises(ValueError, match="Port .* is already used by instance"):
        deploy.install("second", port=port, home=fake.tmp / "b", out=lambda *_: None)
    with pytest.raises(ValueError, match="State directory"):
        deploy.install("second", port=free_port(), home=fake.tmp / "a", out=lambda *_: None)
    deploy.install("second", port=free_port(), home=fake.tmp / "b", out=lambda *_: None)
    assert (fake.units / "cliweave-second.service").exists()
    with pytest.raises(ValueError):
        deploy.unit_name("../escape")


def test_occupied_port_and_missing_systemd_fail_before_writing(fake, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        with pytest.raises(ValueError, match="occupied by another process"):
            deploy.install(port=sock.getsockname()[1], home=fake.tmp / "h", out=lambda *_: None)
    monkeypatch.setattr(deploy, "SYSTEMCTL", str(fake.tmp / "missing-systemctl"))
    with pytest.raises(OSError, match="foreground mode"):
        deploy.install(port=free_port(), home=fake.tmp / "h", out=lambda *_: None)
    assert not fake.units.exists()


def test_linger_only_with_explicit_flag(fake):
    deploy.install(port=free_port(), home=fake.tmp / "h", enable_linger=True, out=lambda *_: None)
    assert any(c.startswith("enable-linger ") for c in calls(fake))


def test_uninstall_keeps_state_directory(fake):
    home = fake.tmp / "h"
    deploy.install(port=free_port(), home=home, out=lambda *_: None)
    lines = []
    assert deploy.uninstall(out=lines.append) == 0
    assert not (fake.units / "cliweave.service").exists() and (home / "client.key").exists()
    assert "--user disable --now cliweave.service" in calls(fake) and "is retained" in lines[0]
    assert deploy.uninstall(out=lines.append) == 0


def test_status_json_reports_fixes_and_exit_code(fake, capsys, monkeypatch):
    port = free_port()
    deploy.install(port=port, home=fake.tmp / "h", out=lambda *_: None)
    monkeypatch.setattr(deploy, 'health', lambda *a, **k: {'ok': False})
    assert cli.main(["service", "status", "--json"]) == 3
    state = json.loads(capsys.readouterr().out)
    assert state["owned"] and state["enabled"] == "enabled" and state["active"] == "active" and state["linger"] == "no"
    assert state["port"] == port and state["exposure"] == "loopback" and state["installed_version"] == __version__


def test_version_mismatch_visible(fake, monkeypatch):
    monkeypatch.setattr(deploy, "health", lambda port, timeout=3: {"ok": True, "version": "0.0.1"})
    state = deploy.service_state(port=free_port(), home=fake.tmp / "h")
    assert not state["version_match"] and any("service restart" in fix for fix in state["fixes"])


def test_doctor_does_not_read_key_contents(fake, monkeypatch, capsys):
    home = fake.tmp / "h"
    deploy.install(port=free_port(), home=home, out=lambda *_: None)
    (home / "management.key").chmod(0o644)
    opened = []
    real_open = open
    monkeypatch.setattr("builtins.open", lambda f, *a, **k: opened.append(str(f)) or real_open(f, *a, **k))
    code = cli.main(["doctor", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and any(c["name"] == "home" and c["status"] == "fail" and "chmod 600" in c["fix"] for c in report["checks"])
    assert not any(path.endswith(".key") for path in opened)
    assert {c["name"] for c in report["checks"]} >= {"python", "server_deps", "port", "service"}


def test_health_exit_codes_and_tunnel(monkeypatch, capsys):
    monkeypatch.setattr(deploy, "health", lambda port, timeout=3: {"ok": port == 1})
    assert cli.main(["health", "--port", "1"]) == 0 and cli.main(["health", "--port", "2"]) == 1
    capsys.readouterr()
    assert cli.main(["tunnel", "--port", "48000"]) == 0
    assert capsys.readouterr().out.startswith("ssh -N -L 48000:127.0.0.1:48000 ")


def test_install_does_not_claim_ready_when_http_probe_fails(fake, monkeypatch):
    ticks = iter([0, 21])
    monkeypatch.setattr(deploy, 'time', SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None))
    monkeypatch.setattr(deploy, 'health', lambda *a, **k: {'ok': False})
    with pytest.raises(OSError, match='failed the CliWeave HTTP health check'):
        deploy.install(port=free_port(), home=fake.tmp/'h', out=lambda *_: None)
    assert (fake.units/'cliweave.service').exists()


def test_open_headless_prints_fragment_url(tmp_path, monkeypatch):
    from cliweave.accounts import Store
    store = Store(tmp_path / "h")
    key = store.key("management")
    monkeypatch.setattr(deploy, "health", lambda port, timeout=3: {"ok": True})
    monkeypatch.setenv("SSH_CONNECTION", "1 2 3 4")
    lines = []
    assert deploy.open_console(port=48001, home=tmp_path / "h", out=lines.append) == 0
    assert lines[0].startswith("No local graphical session") and lines[-1].endswith(f"http://127.0.0.1:48001/#key={key}")
