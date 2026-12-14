"""English help, errors, and console assets without altering Unicode payload support."""
from contextlib import redirect_stdout
from importlib.resources import files
from io import StringIO

import pytest

from cliweave.cli import main


def test_cli_help_is_english():
    output = StringIO()
    with redirect_stdout(output), pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0
    assert "Official CLIs own authentication" in output.getvalue()
    assert "Hand the terminal to an unmodified native CLI" in output.getvalue()


def test_console_declares_english_and_preserves_unknown_usage():
    web = files("cliweave").joinpath("web")
    html = web.joinpath("console.html").read_text()
    script = web.joinpath("console.js").read_text()
    assert '<html lang="en-US">' in html
    assert 'aria-label="Main navigation"' in html
    assert "Unknown usage is never treated as zero" in html
    assert "toLocaleString('en-US')" in script
    assert "Intl.DateTimeFormat('en-US'" in script
    assert "Remaining ${window.remaining_percent}%" in script
    assert "Provider quotas are not reset and disabled accounts remain disabled." in script


def test_owned_runtime_text_is_english():
    package = files("cliweave")
    paths = [entry for entry in package.iterdir() if entry.name.endswith(".py")]
    paths.extend(entry for entry in package.joinpath("web").iterdir()
                 if entry.name.endswith((".html", ".js", ".css")))
    for entry in paths:
        text = entry.read_text()
        assert not any(0x3400 <= ord(char) <= 0x9FFF for char in text), entry.name
