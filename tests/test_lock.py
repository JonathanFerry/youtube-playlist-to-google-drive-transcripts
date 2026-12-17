"""One writer per destination folder."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from threading import Barrier, BrokenBarrierError
from unittest.mock import patch

import pytest

from tests.support import (
    MockedServices,
)
from yt2drive.pipeline import lock

LOCK_HOLDER = """
import sys, time
sys.path.insert(0, {root!r})
from yt2drive.pipeline import lock
from pathlib import Path
lock.LOCK_DIR = Path({lockdir!r})
try:
    with lock.FolderLock("F", sys.argv[1]):
        print("GOT", flush=True)
        time.sleep(float(sys.argv[2]))
except lock.AlreadyRunning:
    print("REFUSED", flush=True)
"""


class Locking(unittest.TestCase):
    """Locking across real separate processes."""

    def setUp(self):

        self.sp = subprocess
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = str(Path(__file__).resolve().parent.parent)
        self.script = self.tmp / "holder.py"
        self.script.write_text(LOCK_HOLDER.format(root=root, lockdir=str(self.tmp / ".locks")))

    def start(self, label, hold):
        return self.sp.Popen(
            [sys.executable, str(self.script), label, str(hold)], stdout=self.sp.PIPE, text=True
        )

    def test_two_processes_one_winner(self):
        # Long enough for every contender to start; Windows starts slower.
        hold = 4 if os.name == "nt" else 1.5
        procs = [self.start(f"p{i}", hold) for i in range(4)]
        outs = sorted(p.communicate(timeout=30)[0].strip() for p in procs)
        self.assertEqual(outs.count("GOT"), 1, outs)

    def test_crashed_owner_does_not_block(self):
        holder = self.start("crash", 60)
        self.assertEqual(holder.stdout.readline().strip(), "GOT")
        holder.kill()
        holder.wait(timeout=10)
        holder.stdout.close()
        # Windows releases a dead process's locks soon after it exits,
        # though not always at once.
        for _ in range(20 if os.name == "nt" else 1):
            nxt = self.start("next", 0)
            out = nxt.communicate(timeout=30)[0].strip().splitlines()
            if out[-1:] == ["GOT"]:
                break
            time.sleep(0.25)
        self.assertEqual(out[-1], "GOT", out)

    def test_different_folders_do_not_block_each_other(self):
        with patch.object(lock, "LOCK_DIR", self.tmp / ".locks"):
            with lock.FolderLock("F1", "a"), lock.FolderLock("F2", "b"):
                pass

    def test_folder_id_cannot_leave_the_lock_directory(self):
        with patch.object(lock, "LOCK_DIR", self.tmp / ".locks"), self.assertRaises(SystemExit):
            lock.FolderLock("../escaped", "a")
        self.assertFalse((self.tmp / "escaped.lock").exists())


class LockRace(MockedServices):
    """Two threads racing for one lock."""

    def test_two_simultaneous_writers(self):
        # Pause each contender just after checking an absent lock file.
        # No real PID checks, process signals or live files.
        initial, arrived = Barrier(2), Barrier(2)
        original = Path.exists
        target = lock.LOCK_DIR / "F.lock"
        winners = []

        def exists(path):
            answer = original(path)
            if path == target and not answer:
                try:
                    initial.wait(timeout=2)
                except BrokenBarrierError:
                    pass
            return answer

        def attempt(label):
            try:
                with lock.FolderLock("F", label):
                    winners.append(label)
                    arrived.wait(timeout=3)
            except lock.AlreadyRunning:
                arrived.abort()
            except BrokenBarrierError:
                pass

        with (
            patch.object(lock, "_pid_alive", return_value=True),
            patch.object(Path, "exists", exists),
            ThreadPoolExecutor(2) as pool,
        ):
            list(pool.map(attempt, ("one", "two")))
        self.assertEqual(len(winners), 1, winners)


class InProcess(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(lock, "LOCK_DIR", tmp / ".locks"))
        self.path = lock._lock_path("TESTFOLDER_UNITTEST")

    def test_created_and_released(self):
        with lock.FolderLock("TESTFOLDER_UNITTEST", "job-a"):
            self.assertTrue(self.path.exists())
        self.assertFalse(self.path.exists())

    def test_second_holder_is_refused(self):
        with lock.FolderLock("TESTFOLDER_UNITTEST", "job-a"):
            with self.assertRaises(lock.AlreadyRunning):
                with lock.FolderLock("TESTFOLDER_UNITTEST", "job-b"):
                    pass

    def test_stale_lock_file_is_reclaimed(self):
        self.path.write_text('{"pid": 999999, "label": "ghost", "started": "then"}')
        with redirect_stdout(io.StringIO()):
            with lock.FolderLock("TESTFOLDER_UNITTEST", "job-c"):
                pass

    def test_released_after_an_exception(self):
        with self.assertRaises(RuntimeError):
            with lock.FolderLock("TESTFOLDER_UNITTEST", "job-d"):
                raise RuntimeError("boom")
        self.assertFalse(self.path.exists())


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_lock_directory_and_files_are_private(tmp_path, monkeypatch):
    import stat

    lockdir = tmp_path / "locks"
    monkeypatch.setattr(lock, "LOCK_DIR", lockdir)
    with lock.FolderLock("FOLDER0001", "m.json"):
        assert stat.S_IMODE(lockdir.stat().st_mode) == 0o700
        assert stat.S_IMODE((lockdir / "FOLDER0001.lock").stat().st_mode) == 0o600


def test_a_held_lock_can_be_read_by_status(tmp_path, monkeypatch):
    # Windows locks byte ranges against reading, so the lock must not
    # cover the pid and label that status and the watchdog read.
    monkeypatch.setattr(lock, "LOCK_DIR", tmp_path)
    with lock.FolderLock("FOLDER0001", "m.json"):
        held = lock.held_locks()
        out = subprocess.run(
            [sys.executable, "-c", f"print(open({str(tmp_path / 'FOLDER0001.lock')!r}).read())"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    assert [(h["pid"], h["label"]) for h in held] == [(os.getpid(), "m.json")]
    assert f'"pid": {os.getpid()}' in out.stdout, out.stderr
    assert not (tmp_path / "FOLDER0001.lock").exists()
    assert lock.held_locks() == []


def test_a_finished_process_is_not_alive():
    child = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert lock._pid_alive(os.getpid())
    assert not lock._pid_alive(int(child.stdout))


def test_a_leftover_lock_file_is_not_reported_as_held(tmp_path, monkeypatch):
    monkeypatch.setattr(lock, "LOCK_DIR", tmp_path)
    child = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    (tmp_path / "FOLDER0001.lock").write_text(
        f'{{"pid": {int(child.stdout)}, "label": "m.json"}}', encoding="utf-8"
    )
    assert lock.held_locks() == []


class Manifests(unittest.TestCase):
    """Two runs on different folders may not save the same manifest file."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(lock, "LOCK_DIR", self.tmp / ".locks"))

    def test_a_manifest_in_use_for_another_folder_is_refused(self):
        with lock.ManifestLock(self.tmp / "shared.json", "FOLDERA0001", "shared.json"):
            with self.assertRaises(lock.AlreadyRunning) as refused:
                with lock.ManifestLock(self.tmp / "shared.json", "FOLDERB0001", "shared.json"):
                    pass
        self.assertIn("Manifest shared.json is already in use", str(refused.exception))
        self.assertIn("folder FOLDERA0001", str(refused.exception))
        # Released: the next run gets it.
        with lock.ManifestLock(self.tmp / "shared.json", "FOLDERB0001"):
            pass

    def test_names_that_differ_only_in_case_are_one_manifest(self):
        with lock.ManifestLock(self.tmp / "Shared.json", "FOLDERA0001"):
            with self.assertRaises(lock.AlreadyRunning):
                with lock.ManifestLock(self.tmp / "shared.json", "FOLDERB0001"):
                    pass

    def test_other_manifests_and_status_are_unaffected(self):
        with (
            lock.FolderLock("FOLDERA0001", "a.json"),
            lock.ManifestLock(self.tmp / "a.json", "FOLDERA0001", "a.json"),
            lock.ManifestLock(self.tmp / "b.json", "FOLDERB0001", "b.json"),
        ):
            # One line per run in status: the folder lock, not the manifest's.
            self.assertEqual([h["label"] for h in lock.held_locks()], ["a.json"])

    def test_run_locked_takes_the_manifest_too(self):
        with (
            redirect_stdout(io.StringIO()),
            lock.ManifestLock(self.tmp / "m.json", "FOLDERA0001"),
        ):
            ran = []
            rc = lock.run_locked(
                "FOLDERB0001", "bootstrap", lambda: ran.append(1) or 0, self.tmp / "m.json"
            )
        self.assertEqual((rc, ran), (lock.EXIT_LOCKED, []))
        self.assertEqual(lock.run_locked("FOLDERB0001", "x", lambda: 0, self.tmp / "m.json"), 0)
