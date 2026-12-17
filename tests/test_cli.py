"""The yt2drive command passes arguments through to the existing entry points."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from yt2drive import cli as yt2drive


def test_help_lists_every_command(capsys):
    assert yt2drive.main([]) == 0
    out = capsys.readouterr().out
    for name in yt2drive.COMMANDS:
        assert name in out


def test_unknown_command(capsys):
    assert yt2drive.main(["nope"]) == 2
    assert "unknown command" in capsys.readouterr().err


def test_version(capsys):
    assert yt2drive.main(["--version"]) == 0
    assert capsys.readouterr().out.startswith("yt2drive ")


@pytest.mark.parametrize("name", sorted(yt2drive.COMMANDS))
def test_every_command_imports(name):
    import importlib

    assert callable(importlib.import_module(yt2drive.COMMANDS[name][0]).main)


def test_arguments_and_exit_code_pass_through():
    seen = {}

    def fake_main():
        import sys

        seen["argv"] = list(sys.argv)
        return 4

    with patch("yt2drive.sync.main", fake_main), patch("sys.argv", ["yt2drive"]):
        assert yt2drive.main(["sync", "--apply", "--limit", "3"]) == 4
        assert sys.argv == ["yt2drive"]  # restored afterwards
    assert seen["argv"] == ["yt2drive sync", "--apply", "--limit", "3"]


def test_system_exit_becomes_the_exit_code():
    def fake_main():
        raise SystemExit(3)

    with patch("yt2drive.queue.main", fake_main), patch("sys.argv", ["yt2drive"]):
        assert yt2drive.main(["queue"]) == 3


def test_system_exit_message_is_printed(capsys):
    def fake_main():
        raise SystemExit("Missing /x/config.toml")

    with patch("yt2drive.sync.main", fake_main), patch("sys.argv", ["yt2drive"]):
        assert yt2drive.main(["sync"]) == 1
    assert "Missing /x/config.toml" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["sync", "queue", "status"])
def test_ctrl_c_is_one_line_and_exit_130(name, capsys):
    def fake_main():
        raise KeyboardInterrupt

    module = yt2drive.COMMANDS[name][0]
    with patch(f"{module}.main", fake_main), patch("sys.argv", ["yt2drive"]):
        assert yt2drive.main([name]) == 130
    captured = capsys.readouterr()
    assert captured.err.strip() == f"yt2drive {name}: interrupted (Ctrl-C)."
    assert "Traceback" not in captured.err + captured.out


def test_missing_config_is_reported(tmp_path):
    """End to end, in a fresh process with an empty home directory."""
    import os
    import subprocess

    root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "YT2DRIVE_HOME": str(tmp_path)}
    for command in ("sync", "check-auth"):
        proc = subprocess.run(
            [sys.executable, "-m", "yt2drive", command],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 1
        assert "config.toml" in proc.stderr


def test_package_main_is_the_command(capsys):
    # Installs made before the code moved into the package point their
    # yt2drive script at yt2drive:main.
    import yt2drive as package

    assert package.main(["--version"]) == 0
    assert capsys.readouterr().out.startswith("yt2drive ")
