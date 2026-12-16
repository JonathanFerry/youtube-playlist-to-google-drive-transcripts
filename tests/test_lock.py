"""One writer per destination folder."""

from __future__ import annotations

import io
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from threading import Barrier, BrokenBarrierError
from unittest.mock import patch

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
        procs = [self.start(f"p{i}", 1.5) for i in range(4)]
        outs = sorted(p.communicate(timeout=30)[0].strip() for p in procs)
        self.assertEqual(outs.count("GOT"), 1, outs)

    def test_crashed_owner_does_not_block(self):
        holder = self.start("crash", 60)
        self.assertEqual(holder.stdout.readline().strip(), "GOT")
        holder.kill()
        holder.wait(timeout=10)
        holder.stdout.close()
        nxt = self.start("next", 0)
        out = nxt.communicate(timeout=30)[0].strip().splitlines()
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


def test_lock_directory_and_files_are_private(tmp_path, monkeypatch):
    import stat

    lockdir = tmp_path / "locks"
    monkeypatch.setattr(lock, "LOCK_DIR", lockdir)
    with lock.FolderLock("FOLDER0001", "m.json"):
        assert stat.S_IMODE(lockdir.stat().st_mode) == 0o700
        assert stat.S_IMODE((lockdir / "FOLDER0001.lock").stat().st_mode) == 0o600
