"""Manifest state on disk."""

from __future__ import annotations

import errno
import os

import pytest

from yt2drive.pipeline import manifest as mf


def test_folder_mismatch_refuses_to_run(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    m = mf.Manifest(tmp_path / "x.json", "FOLDER_A")
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED))
    m.save()
    with pytest.raises(mf.ManifestError) as stop:
        mf.Manifest.load_or_new("FOLDER_B", "x.json")
    assert "x.json is for folder : FOLDER_A" in str(stop.value)
    assert "this run writes to folder : FOLDER_B (from config.toml)" in str(stop.value)
    with pytest.raises(mf.ManifestError) as stop:
        mf.Manifest.load_or_new("FOLDER_B", "x.json", folder_source="jobs.toml or --folder-id")
    assert "(from jobs.toml or --folder-id)" in str(stop.value)


def test_unknown_entry_keys_are_ignored(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    row = {"video_id": "v", "status": mf.COMPLETED, "added_later": 1}
    (tmp_path / "x.json").write_text(json.dumps({"folder_id": "F", "entries": {"v": row}}))
    m = mf.Manifest.load_or_new("F", "x.json")
    assert m.is_done("v")
    m.save()
    saved = json.loads((tmp_path / "x.json").read_text())
    assert saved["schema"] == mf.SCHEMA
    assert "added_later" not in saved["entries"]["v"]


@pytest.mark.parametrize(
    "text",
    ['{"folder_id": "F", "entr', "[]", '{"entries": {"v": {"status": "completed"}}}', "\udcff"],
)
def test_unreadable_manifest_stops_with_its_path(tmp_path, monkeypatch, text):
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    (tmp_path / "x.json").write_text(text, encoding="utf-8", errors="surrogateescape")
    with pytest.raises(mf.ManifestError) as stop:
        mf.Manifest.load_or_new("F", "x.json")
    assert "x.json is unreadable" in str(stop.value)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_new_state_directory_is_private(tmp_path, monkeypatch):
    import os
    import stat

    state = tmp_path / "state"
    monkeypatch.setattr(mf, "BASE_DIR", state)
    old = os.umask(0o022)
    try:
        mf.Manifest(state / "x.json", "F").save()
    finally:
        os.umask(old)
    assert stat.S_IMODE(state.stat().st_mode) == 0o700


def test_save_fsyncs_a_writable_handle(tmp_path, monkeypatch):
    # Windows flushes with FlushFileBuffers, which needs a writable handle:
    # os.fsync on a read-only descriptor fails there with EBADF.
    real_fsync = os.fsync

    def windows_fsync(fd):
        if _read_only(fd):
            raise OSError(errno.EBADF, "Bad file descriptor")
        return real_fsync(fd)

    monkeypatch.setattr(mf.os, "fsync", windows_fsync)
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    m = mf.Manifest(tmp_path / "x.json", "F")
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED, title="Café – 日本"))
    m.save()
    again = mf.Manifest.load_or_new("F", "x.json")
    assert again.get("v").title == "Café – 日本"
    assert not list(tmp_path.glob(".x.json.*.tmp"))
    # The same bytes on every platform: no "\r\n" on Windows.
    assert b"\r\n" not in (tmp_path / "x.json").read_bytes()


def _read_only(fd: int) -> bool:
    try:
        os.write(fd, b"")
    except OSError:
        return True
    return False


def test_failed_save_keeps_the_old_file(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    m = mf.Manifest(tmp_path / "x.json", "F")
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED))
    m.save()
    before = (tmp_path / "x.json").read_bytes()

    def broken_fsync(fd):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(mf.os, "fsync", broken_fsync)
    m.record(mf.Entry(video_id="w", status=mf.COMPLETED))
    with pytest.raises(mf.ManifestSaveError):
        m.save()
    assert (tmp_path / "x.json").read_bytes() == before
    assert not list(tmp_path.glob(".x.json.*.tmp"))


def test_save_waits_for_a_reader_on_windows(tmp_path, monkeypatch):
    # Windows cannot replace a file that another process has open.
    real_replace = os.replace
    busy = [PermissionError(13, "Access is denied")] * 2

    def replace(src, dst):
        if busy:
            raise busy.pop()
        real_replace(src, dst)

    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    monkeypatch.setattr(mf, "REPLACE_ATTEMPTS", 5)
    monkeypatch.setattr(mf, "REPLACE_PAUSE", 0)
    monkeypatch.setattr(mf.os, "replace", replace)
    m = mf.Manifest(tmp_path / "x.json", "F")
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED))
    m.save()
    assert mf.Manifest.load_or_new("F", "x.json").is_done("v")

    busy[:] = [PermissionError(13, "Access is denied")] * 5
    with pytest.raises(mf.ManifestSaveError):
        m.save()
    assert not list(tmp_path.glob(".x.json.*.tmp"))


def test_interrupted_save_leaves_no_temporary_file(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    m = mf.Manifest(tmp_path / "x.json", "F")
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED))
    m.save()
    before = (tmp_path / "x.json").read_bytes()

    def ctrl_c(fd):
        raise KeyboardInterrupt

    monkeypatch.setattr(mf.os, "fsync", ctrl_c)
    m.record(mf.Entry(video_id="w", status=mf.COMPLETED))
    with pytest.raises(KeyboardInterrupt):
        m.save()
    assert (tmp_path / "x.json").read_bytes() == before
    assert not list(tmp_path.glob(".x.json.*.tmp"))


@pytest.mark.parametrize(
    "name",
    [
        "credentials.json",
        "Credentials.JSON",
        "token.json",
        "token-work.json",
        "client_secret_123.apps.googleusercontent.com.json",
        "config.toml",
        "jobs.toml",
        "jobs",
        "sub/token.json",
        "..\\credentials.json",
        "",
    ],
)
def test_names_kept_beside_the_manifests_are_refused(name):
    assert mf.manifest_name_problem(name)
    with pytest.raises(Exception, match="choose another name|not a file name"):
        mf.manifest_name(name)


@pytest.mark.parametrize(
    "name", ["manifest.json", "talks.json", "sub/talks.json", "configs.json", "jobsite.json"]
)
def test_ordinary_manifest_names_are_accepted(name):
    assert mf.manifest_name_problem(name) == ""
    assert mf.manifest_name(name) == name
