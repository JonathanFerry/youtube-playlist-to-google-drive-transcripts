"""
lock.py - one writer per destination folder, and per manifest.

An exclusive per-folder lock held for the whole run, so two writers can
never duplicate every document in a folder. A run that saves a manifest
also locks that manifest file, so two runs on different folders that
were given the same manifest name cannot overwrite each other's records. It is an operating-system
lock on an open file (flock on macOS and Linux, msvcrt on Windows), which
the OS grants to one holder and releases when that process exits, so a
crashed run never blocks the next one. The pid and label written into
the file are informational.

Every command that changes a folder or its manifest takes it. A local
lock cannot coordinate two computers.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from yt2drive.pipeline import log as plog
from yt2drive.pipeline import paths
from yt2drive.pipeline.exits import EXIT_LOCKED

log = plog.get("lock")

LOCK_DIR = paths.STATE_DIR / ".locks"

# A Windows lock is on a byte range and stops other processes reading the
# bytes it covers, so it covers one byte far past the pid and label, which
# status and the watchdog still need to read.
_WIN_LOCK_OFFSET = 1 << 30

if sys.platform == "win32":  # pragma: no cover - runs only on Windows
    import ctypes
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

    from ctypes import wintypes

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _ERROR_ACCESS_DENIED = 5
    _STILL_ACTIVE = 259
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    def _windows_pid_alive(pid: int) -> bool:
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # Access denied: it exists, owned by someone else.
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            code = wintypes.DWORD()
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)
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


# Windows opens files in text mode unless told otherwise.
_O_BINARY = getattr(os, "O_BINARY", 0)


def _release(fd: int) -> None:
    try:
        _unlock(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class AlreadyRunning(Exception):
    """Another instance holds the lock for this folder or manifest."""


def _lock_path(folder_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", folder_id):
        raise SystemExit(f"folder ID {folder_id!r} cannot be used as a lock file name")
    paths.ensure_dir(LOCK_DIR, private=True)
    return LOCK_DIR / f"{folder_id}.lock"


def _pid_alive(pid: int) -> bool:
    """Whether a process with this pid still exists.

    Signal 0 checks existence without sending anything on POSIX. On
    Windows os.kill(pid, 0) TERMINATES the process, so the process is
    looked up through the Windows API instead.
    """
    if sys.platform == "win32":  # pragma: no cover - runs only on Windows
        return _windows_pid_alive(pid)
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

    def _busy(self, pid: int, held: dict) -> str:
        return (
            f"Folder {self.folder_id} is already being written by "
            f"pid {pid or '?'} (started {held.get('started', '?')}, "
            f"{held.get('label', 'unknown job')}).\n"
            f"Two writers on one folder duplicate every document. "
            f"Wait for it to finish, or stop it first."
        )

    def __enter__(self) -> "FolderLock":
        while True:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | _O_BINARY, 0o600)
            if not _try_lock(fd):
                held = _read_owner(fd)
                os.close(fd)
                raise AlreadyRunning(self._busy(int(held.get("pid", 0) or 0), held))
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
        if sys.platform == "win32":  # pragma: no cover - runs only on Windows
            # Windows cannot remove a file while it is open, so release it
            # first. If another process opened it in between, the removal
            # fails and that process locks the file still at this path.
            _release(fd)
            self._remove()
        else:
            # Remove the file while still holding the lock, so a waiting
            # opener of the old file sees the path change (see __enter__).
            self._remove()
            _release(fd)
        # Releasing never masks an exception leaving the guarded block.
        return None

    def _remove(self) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass


class ManifestLock(FolderLock):
    """Refuse to start if another process is saving this manifest file.

    The folder lock alone cannot see two first runs on different folders
    that share a manifest name: each would save its own records over the
    other's. The lock file is named by a hash of the manifest's path
    (lowercased, so names that differ only in case share it on every
    system), in a subdirectory that held_locks does not list, since the
    same run already shows there under its folder lock.
    """

    def __init__(self, manifest_path: Path, folder_id: str, label: str = ""):
        self.folder_id = folder_id
        self.label = label
        self.manifest = manifest_path
        key = os.path.normcase(str(manifest_path.resolve())).lower()
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        paths.ensure_dir(LOCK_DIR, private=True)
        self.path = paths.ensure_dir(LOCK_DIR / "manifests", private=True) / f"{digest}.lock"
        self._fd = None

    def _busy(self, pid: int, held: dict) -> str:
        return (
            f"Manifest {self.manifest.name} is already in use by pid {pid or '?'} "
            f"(started {held.get('started', '?')}, folder {held.get('folder_id', '?')}).\n"
            f"Two runs saving one manifest lose each other's records. Give each "
            f"folder its own manifest (--manifest), or wait for that run to finish."
        )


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


def run_locked(folder_id: str, label: str, fn, manifest: Path | None = None) -> int:
    """Run fn() holding the folder's lock, and the manifest's when given.

    Returns 3 if another writer has either.
    """
    try:
        with FolderLock(folder_id, label), _manifest_lock(manifest, folder_id, label):
            return fn()
    except AlreadyRunning as exc:
        log.error(f"\nREFUSING TO START\n\n{exc}\n")
        return EXIT_LOCKED


def _manifest_lock(manifest: Path | None, folder_id: str, label: str):
    return ManifestLock(manifest, folder_id, label) if manifest else contextlib.nullcontext()
