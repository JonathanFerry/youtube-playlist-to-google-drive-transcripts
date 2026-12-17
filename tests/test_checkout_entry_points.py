"""run.py, run_queue.py, pipeline/ and tools/ in a checkout forward to the yt2drive package."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _modules(folder: str) -> list[str]:
    return sorted(p.stem for p in (ROOT / folder).glob("*.py") if p.stem != "__init__")


def test_every_module_has_a_forwarder():
    assert _modules("pipeline") == _modules("yt2drive/pipeline")
    assert _modules("tools") == _modules("yt2drive/tools")


@pytest.mark.parametrize(
    "old, new",
    [("run", "yt2drive.sync"), ("run_queue", "yt2drive.queue")]
    + [(f"pipeline.{m}", f"yt2drive.pipeline.{m}") for m in _modules("yt2drive/pipeline")]
    + [(f"tools.{m}", f"yt2drive.tools.{m}") for m in _modules("yt2drive/tools")],
)
def test_old_import_paths_are_the_same_modules(old, new):
    # The same module object, so patching or reading either name sees one state.
    assert importlib.import_module(old) is importlib.import_module(new)


def test_old_from_imports_give_the_same_objects():
    from pipeline.lock import FolderLock
    from run import process_one
    from yt2drive.pipeline import lock
    from yt2drive.sync import process_one as new_process_one

    assert FolderLock is lock.FolderLock and process_one is new_process_one


def _help(*args: str) -> str:
    proc = subprocess.run(
        [sys.executable, *args, "--help"], cwd=ROOT, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


@pytest.mark.parametrize(
    "old, new",
    [(["run.py"], ["-m", "yt2drive.sync"]), (["run_queue.py"], ["-m", "yt2drive.queue"])]
    + [(["-m", f"tools.{m}"], ["-m", f"yt2drive.tools.{m}"]) for m in _modules("yt2drive/tools")],
)
def test_old_commands_run_the_package(old, new):
    old_help, new_help = _help(*old), _help(*new)
    # argparse names the program after argv[0]; the options are the same.
    assert old_help.split("options:")[-1] == new_help.split("options:")[-1]


@pytest.mark.parametrize("tool", _modules("yt2drive/tools"))
def test_tool_files_run_as_scripts_without_an_install(tool, tmp_path):
    # python tools/<tool>.py from a checkout whose venv has only the
    # requirements installed: -S skips the .pth files, so the editable
    # install is invisible and only site-packages itself is on the path.
    import site
    import sysconfig

    pythonpath = [sysconfig.get_paths()["purelib"], *site.getsitepackages()]
    env = {"PYTHONPATH": os.pathsep.join(pythonpath), "PATH": os.pathsep.join(["/usr/bin", "/bin"])}
    # Windows needs SYSTEMROOT to start Python, and these to find the home
    # and application-data folders.
    for name in ("SYSTEMROOT", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA"):
        if name in os.environ:
            env[name] = os.environ[name]
    proc = subprocess.run(
        [sys.executable, "-S", str(ROOT / "tools" / f"{tool}.py"), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "usage:" in proc.stdout
