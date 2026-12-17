import pytest

from cliweave import deploy


@pytest.mark.parametrize("limit", [0, 257])
def test_invalid_capacity_rejected_before_unit_creation(tmp_path, monkeypatch, limit):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    with pytest.raises(ValueError, match="Session limit"):
        deploy.install(max_sessions=limit, start=False)
    assert not list(tmp_path.rglob("*.service"))


def test_systemd_exec_dollars_and_control_characters():
    text = deploy.render_unit('default', 48000, '/tmp/$HOME', model='fixture', timeout=10, max_sessions=1, environment={})
    assert '"/tmp/$$HOME"' in text
    with pytest.raises(ValueError):
        deploy.render_unit('default', 48000, '/tmp/\nExecStart=bad', model='fixture', timeout=10, max_sessions=1, environment={})


def test_uninstall_failure_keeps_unit_and_data(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path))
    unit = deploy.unit_dir() / deploy.unit_name('default')
    unit.parent.mkdir(parents=True)
    unit.write_text('X-CliWeave-Instance=default\nX-CliWeave-Home=/private/state\n')
    def fail(*args):
        raise OSError('manager unavailable')
    monkeypatch.setattr(deploy, '_systemctl', fail)
    with pytest.raises(OSError):
        deploy.uninstall()
    assert unit.exists()
