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
    # 1, "fix the setup": 2 would tell a scheduler to try again later.
    assert yt2drive.main(["nope"]) == 1
    assert "unknown command" in capsys.readouterr().err
    assert yt2drive.main(["--bogus"]) == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["sync", "--bogus"],
        ["sync", "--limit", "-1"],
        ["sync", "--limit", "x"],
        ["sync", "--file-format", "docx"],
        ["queue", "--bogus"],
        ["queue", "--wait-for-pid", "x"],
        ["watchdog", "--interval", "-5"],
        ["watchdog", "--interval", "0"],
        ["status", "--interval", "0"],
        ["status", "--watch", "--interval", "-1"],
        *[[name, "--bogus"] for name in sorted(yt2drive.COMMANDS) if name not in ("sync", "queue")],
    ],
    ids=" ".join,
)
def test_a_bad_command_line_exits_1_with_the_usage(argv, capsys):
    with patch("sys.argv", ["yt2drive"]):
        assert yt2drive.main(argv) == 1
    err = capsys.readouterr().err
    assert err.startswith(f"usage: yt2drive {argv[0]} ")
    assert f"yt2drive {argv[0]}: error: " in err


def test_an_interval_below_one_second_is_refused_before_anything_runs(capsys):
    # time.sleep(-5) raised a ValueError traceback; 0 would spin.
    for argv in (["watchdog", "--interval", "-5"], ["status", "--watch", "--interval", "0"]):
        with patch("sys.argv", ["yt2drive"]), patch("time.sleep") as sleep:
            assert yt2drive.main(argv) == 1
        sleep.assert_not_called()
        err = capsys.readouterr().err
        assert "argument --interval: must be 1 or more" in err
        assert "Traceback" not in err


def test_a_bad_command_line_exits_1_from_the_modules_too():
    """python -m yt2drive.sync, python -m yt2drive.queue and a tool module."""
    import subprocess

    root = Path(__file__).resolve().parent.parent
    for module in ("yt2drive.sync", "yt2drive.queue", "yt2drive.tools.status"):
        proc = subprocess.run(
            [sys.executable, "-m", module, "--bogus"], cwd=root, capture_output=True, text=True
        )
        assert proc.returncode == 1, (module, proc.stderr)
        assert "error: unrecognized arguments: --bogus" in proc.stderr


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
        # sync stops with the message; check-auth lists it as a failed check.
        out = proc.stderr if command == "sync" else proc.stdout
        assert "config.toml" in out and "Missing" in out


def test_package_main_is_the_command(capsys):
    # Installs made before the code moved into the package point their
    # yt2drive script at yt2drive:main.
    import yt2drive as package

    assert package.main(["--version"]) == 0
    assert capsys.readouterr().out.startswith("yt2drive ")


def _codes_in_help(module) -> list[int]:
    import re

    return [int(c) for c in re.findall(r"^  (\d+) ", module.__doc__.split("Exit status:")[1], re.M)]


def _codes_in_usage(heading: str) -> list[int]:
    import re

    text = (Path(__file__).resolve().parents[1] / "docs" / "usage.md").read_text(encoding="utf-8")
    table = text.split(heading, 1)[1].split("\n\n")[1]
    return [int(c) for c in re.findall(r"^\| (\d+) \|", table, re.M)]


def test_every_command_describes_itself_and_lists_its_exit_statuses(capsys):
    for name in yt2drive.COMMANDS:
        with patch("sys.argv", ["yt2drive"]):
            assert yt2drive.main([name, "--help"]) == 0
        out = capsys.readouterr().out
        usage, description = out.split("\n\n")[:2]
        assert usage.startswith(f"usage: yt2drive {name}"), name
        assert description[:1].isupper() and ".py" not in description, (name, description)
        assert "\nexit status:\n" in out, name


def test_exit_codes_in_help_and_docs_agree(capsys):
    from yt2drive import queue, sync

    assert _codes_in_help(sync) == [0, 1, 2, 3, 4, 5, 6, 130]
    assert _codes_in_help(queue) == [0, 1, 2, 4, 6, 130]
    assert _codes_in_usage("`yt2drive sync`:") == _codes_in_help(sync)
    assert _codes_in_usage("`yt2drive queue --apply`:") == _codes_in_help(queue)
    for name in ("sync", "queue"):
        with patch("sys.argv", ["yt2drive"]):
            assert yt2drive.main([name, "--help"]) == 0
        out = capsys.readouterr().out
        assert "exit status:\n  0 " in out
        assert "\n  130  interrupted (Ctrl-C)" in out


TOOLS = sorted(n for n, (m, _) in yt2drive.COMMANDS.items() if m.startswith("yt2drive.tools."))


@pytest.mark.parametrize("name", TOOLS)
def test_every_tool_main_handles_ctrl_c(name, capsys):
    """So python -m yt2drive.tools.<tool> exits 130 too."""
    import importlib

    from yt2drive.pipeline import args

    module = importlib.import_module(yt2drive.COMMANDS[name][0])
    with (
        patch.object(args.ArgumentParser, "parse_args", side_effect=KeyboardInterrupt),
        patch("sys.argv", [name]),
    ):
        assert module.main() == 130
    err = capsys.readouterr().err
    assert err.strip() == f"yt2drive {name}: interrupted (Ctrl-C)."


def test_status_watch_exits_130_on_ctrl_c(capsys):
    from yt2drive.tools import status

    with (
        patch.object(status, "snapshot"),
        patch.object(status.time, "sleep", side_effect=KeyboardInterrupt),
        patch("sys.argv", ["status", "--watch"]),
    ):
        assert status.main() == 130
    assert "stopped watching (runs are unaffected)" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="sends SIGINT")
@pytest.mark.parametrize("command", [["yt2drive.tools.status"], ["yt2drive", "status"]])
def test_a_tool_started_as_a_module_exits_130_on_sigint(command, tmp_path):
    import os
    import signal
    import subprocess
    import threading

    root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "YT2DRIVE_HOME": str(tmp_path)}
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", *command, "--watch", "--interval", "60"],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        # A shell that starts the suite in the background ignores SIGINT,
        # and the child would inherit that: give it a real Ctrl-C.
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    guard = threading.Timer(30, proc.kill)  # never hang the suite
    guard.start()
    try:
        # Wait until it is watching, then press Ctrl-C.
        for line in proc.stdout:
            if "Ctrl-C to stop" in line:
                break
        proc.send_signal(signal.SIGINT)
        out, err = proc.communicate(timeout=30)
    finally:
        guard.cancel()
    assert proc.returncode == 130
    assert "Traceback" not in err
    assert "stopped watching" in out


@pytest.mark.parametrize(
    "command, extra",
    [
        ("sync", ["--apply"]),
        ("bootstrap", ["--apply"]),
        ("dedupe", ["--folder-id", "FOLDER0001", "--apply"]),
        ("export", ["--out", "x"]),
        ("audit", []),
    ],
)
@pytest.mark.parametrize("name", ["credentials.json", "token-home.json", "config.toml"])
def test_every_manifest_option_refuses_a_reserved_name(command, extra, name, tmp_path, capsys):
    from yt2drive import cli
    from yt2drive.pipeline import manifest as mf

    secret = tmp_path / name
    secret.write_text('{"installed": {"client_id": "x"}}', encoding="utf-8")
    with patch.object(mf, "BASE_DIR", tmp_path):
        assert cli.main([command, "--manifest", name, *extra]) == 1
    assert "choose another name" in capsys.readouterr().err
    assert secret.read_text(encoding="utf-8") == '{"installed": {"client_id": "x"}}'


def test_exit_statuses_come_from_the_exits_module():
    """No command returns or exits with a bare number: each status is named."""
    import ast

    # Functions whose integer returns are counts or ranks, not exit statuses.
    counts = {"work_order", "rank", "manifest_count", "retained"}
    found = []
    for path in sorted(Path("yt2drive").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef) or fn.name in counts:
                continue
            for node in ast.walk(fn):
                value = None
                if isinstance(node, ast.Return):
                    value = node.value
                elif (
                    isinstance(node, ast.Call)
                    and getattr(node.func, "id", "") == "SystemExit"
                    and node.args
                ):
                    value = node.args[0]
                values = [value]
                if isinstance(value, ast.IfExp):
                    values = [value.body, value.orelse]
                for v in values:
                    if isinstance(v, ast.Constant) and type(v.value) is int:
                        found.append(f"{path}:{v.lineno} {fn.name}")
    assert found == []


@pytest.mark.parametrize("command", sorted(yt2drive.COMMANDS))
def test_exit_status_2_only_ever_means_try_again_later(command):
    import importlib
    import re

    doc = importlib.import_module(yt2drive.COMMANDS[command][0]).__doc__ or ""
    section = doc.split("Exit status:\n", 1)[1]
    entries = dict(re.findall(r"^  (\d+|N)\s+(.*(?:\n {7}.*)*)", section, re.M))
    assert "0" in entries or command == "watchdog", entries
    assert set(entries) <= {"N", "0", "1", "2", "3", "4", "5", "6", "130"}, (command, entries)
    if "2" in entries:
        text = entries["2"]
        assert "refus" not in text, (command, text)
        assert any(w in text for w in ("again later", "try again", "stopped")), (command, text)
