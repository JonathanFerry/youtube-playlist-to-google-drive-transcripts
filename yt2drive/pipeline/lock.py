"""
lock.py - one writer per destination folder.

An exclusive per-folder lock held for the whole run, so two writers can
never duplicate every document in a folder. It is an operating-system
lock on an open file (flock on macOS and Linux, msvcrt on Windows), which
the OS grants to one holder and releases when that process exits, so a
crashed run never blocks the next one. The pid and label written into
the file are informational.

Every command that changes a folder or its manifest takes it. A local
lock cannot coordinate two computers.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from yt2drive.pipeline import log as plog
from yt2drive.pipeline import paths

log = plog.get("lock")

LOCK_DIR = paths.STATE_DIR / ".locks"

if sys.platform == "win32":  # pragma: no cover - not exercised in CI
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class AlreadyRunning(Exception):
    """Another instance holds the lock for this folder."""


def _lock_path(folder_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", folder_id):
        raise SystemExit(f"folder ID {folder_id!r} cannot be used as a lock file name")
    paths.ensure_dir(LOCK_DIR, private=True)
    return LOCK_DIR / f"{folder_id}.lock"


def _pid_alive(pid: int) -> bool:
    """Whether a process with this pid still exists.

    Signal 0 checks existence without sending anything on POSIX. On
    Windows os.kill(pid, 0) TERMINATES the process, so it is never called
    there; the answer is simply "unknown", reported as alive.
    """
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else


def _read_owner(fd: int) -> dict:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 4096)
        return json.loads(raw.decode("utf-8")) if raw.strip() else {}
    except (OSError, ValueError):
        return {}


class FolderLock:
    """Refuse to start if another process holds this folder."""

    def __init__(self, folder_id: str, label: str = ""):
        self.folder_id = folder_id
        self.label = label
        self.path = _lock_path(folder_id)
        self._fd: int | None = None

    def __enter__(self) -> "FolderLock":
        while True:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            if not _try_lock(fd):
                held = _read_owner(fd)
                os.close(fd)
                pid = int(held.get("pid", 0) or 0)
                raise AlreadyRunning(
                    f"Folder {self.folder_id} is already being written by "
                    f"pid {pid or '?'} (started {held.get('started', '?')}, "
                    f"{held.get('label', 'unknown job')}).\n"
                    f"Two writers on one folder duplicate every document. "
                    f"Wait for it to finish, or stop it first."
                )
            # The holder we raced may have released and removed the file
            # between our open and our lock. If the path now names another
            # file (or none), our lock guards nothing: start again.
            try:
                same = os.path.samestat(os.fstat(fd), os.stat(self.path))
            except FileNotFoundError:
                same = False
            if same:
                break
            _unlock(fd)
            os.close(fd)

        previous = _read_owner(fd)
        if previous.get("pid"):
            log.info(f"  reclaiming stale lock from pid {previous['pid']} (no longer running)")
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(
            fd,
            json.dumps(
                {
                    "pid": os.getpid(),
                    "label": self.label,
                    "folder_id": self.folder_id,
                    "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                },
                indent=2,
            ).encode("utf-8"),
        )
        self._fd = fd
        return self

    def __exit__(self, *exc) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return None
        try:
            # Remove the file while still holding the lock, so a waiting
            # opener of the old file sees the path change (see __enter__).
            self.path.unlink()
        except OSError:
            pass
        try:
            _unlock(fd)
        except OSError:
            pass
        finally:
            os.close(fd)
        # Releasing never masks an exception leaving the guarded block.
        return None


def held_locks(lock_dir: Path | None = None) -> list[dict]:
    """The lock files whose writing process is still running. Read only.

    Each dict holds pid, label, folder_id and started, as written by
    FolderLock. Nothing is locked or removed here, so a run starting at
    the same moment is never disturbed.
    """
    lock_dir = LOCK_DIR if lock_dir is None else lock_dir
    held = []
    for path in sorted(lock_dir.glob("*.lock")) if lock_dir.is_dir() else []:
        try:
            info = json.loads(path.read_text(encoding="utf-8") or "{}")
            pid = int(info.get("pid", 0) or 0)
        except (OSError, ValueError, AttributeError):
            continue
        if pid > 0 and _pid_alive(pid):
            held.append({**info, "pid": pid, "path": path})
    return held


def run_locked(folder_id: str, label: str, fn) -> int:
    """Run fn() holding the folder's lock. Returns 3 if another writer has it."""
    try:
        with FolderLock(folder_id, label):
            return fn()
    except AlreadyRunning as exc:
        log.error(f"\nREFUSING TO START\n\n{exc}\n")
        return 3
