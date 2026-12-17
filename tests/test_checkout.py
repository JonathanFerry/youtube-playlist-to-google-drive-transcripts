"""Commands run from a source checkout: python -m yt2drive <command>."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from yt2drive.cli import COMMANDS

ROOT = Path(__file__).resolve().parent.parent


def _run(*args: str, cwd: Path = ROOT, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True, text=True)


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_every_command_runs_as_python_m_yt2drive(command):
    proc = _run("-m", "yt2drive", command, "--help")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith(f"usage: yt2drive {command} ")


def test_paths_looks_for_an_existing_setup_in_the_checkout(tmp_path):
    # paths.py looks for an existing setup (config.toml and the like) in
    # the folder that holds the yt2drive package. From a checkout that is
    # the checkout itself, whatever the working directory.
    env = {k: v for k, v in os.environ.items() if k != "YT2DRIVE_HOME"}
    proc = _run(
        "-c",
        "from yt2drive.pipeline import paths; print(paths.REPO)",
        cwd=tmp_path,
        env={**env, "PYTHONPATH": str(ROOT)},
    )
    assert proc.returncode == 0, proc.stderr
    assert Path(proc.stdout.strip()) == ROOT


def test_requirements_txt_lists_the_same_dependencies_as_pyproject():
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    listed = [line.strip() for line in lines if line.strip() and not line.startswith("#")]
    assert listed == project["dependencies"]
