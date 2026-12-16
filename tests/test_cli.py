"""The yt2drive command passes arguments through to the existing entry points."""

from __future__ import annotations

from unittest.mock import patch

import pytest

import yt2drive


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

    with patch("run.main", fake_main), patch("sys.argv", ["yt2drive"]):
        assert yt2drive.main(["sync", "--apply", "--limit", "3"]) == 4
    assert seen["argv"] == ["yt2drive sync", "--apply", "--limit", "3"]


def test_system_exit_becomes_the_exit_code():
    def fake_main():
        raise SystemExit(3)

    with patch("run_queue.main", fake_main), patch("sys.argv", ["yt2drive"]):
        assert yt2drive.main(["queue"]) == 3
