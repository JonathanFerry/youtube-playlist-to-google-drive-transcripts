"""Manifest state on disk."""

from __future__ import annotations

import errno
import json
import logging
import os

import pytest

from yt2drive.pipeline import manifest as mf


def test_folder_mismatch_refuses_to_run(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    m = mf.Manifest(tmp_path / "x.json", "FOLDER_A")
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED, drive_file_id="d1"))
    m.save()
    with pytest.raises(mf.ManifestError) as stop:
        mf.Manifest.load_or_new("FOLDER_B", "x.json")
    assert "x.json is for folder : FOLDER_A" in str(stop.value)
    assert "this run writes to folder : FOLDER_B (from config.toml)" in str(stop.value)
    with pytest.raises(mf.ManifestError) as stop:
        mf.Manifest.load_or_new("FOLDER_B", "x.json", folder_source="jobs.toml or --folder-id")
    assert "(from jobs.toml or --folder-id)" in str(stop.value)


def test_unknown_entry_keys_are_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    row = {"video_id": "v", "status": mf.COMPLETED, "drive_file_id": "d1", "added_later": 1}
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
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED, drive_file_id="d1"))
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
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED, drive_file_id="d1"))
    m.save()
    assert mf.Manifest.load_or_new("F", "x.json").is_done("v")

    busy[:] = [PermissionError(13, "Access is denied")] * 5
    with pytest.raises(mf.ManifestSaveError):
        m.save()
    assert not list(tmp_path.glob(".x.json.*.tmp"))


def test_interrupted_save_leaves_no_temporary_file(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    m = mf.Manifest(tmp_path / "x.json", "F")
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED, drive_file_id="d1"))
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


DONE = {"video_id": "v", "status": "completed", "title": "Talk", "drive_file_id": "d1"}


@pytest.fixture
def load(tmp_path, monkeypatch):
    """Load a manifest with these entries and top-level keys; the file itself must not change."""
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    path = tmp_path / "x.json"

    def load(entries, **top):
        path.write_text(json.dumps({"folder_id": "F", **top, "entries": entries}))
        before = path.read_bytes()
        try:
            return mf.Manifest.load_or_new("F", "x.json")
        finally:
            assert path.read_bytes() == before

    return load


def test_a_completed_entry_without_a_file_is_not_done(load, caplog, monkeypatch):
    # With the schema number also wrong, this was accepted and is_done() said True.
    lost = {**DONE, "drive_file_id": ""}
    with pytest.raises(mf.ManifestError, match="schema is 999"):
        load({"v": lost}, schema=999)
    monkeypatch.setattr(logging.getLogger("yt2drive"), "propagate", True)
    m = load({"v": lost, "w": {**DONE, "video_id": "w"}}, schema=1)
    assert (m.is_done("v"), m.is_done("w")) == (False, True)
    assert (m.get("v").status, m.get("v").note) == (mf.FAILED, mf.NO_FILE)
    assert "1 entries in x.json were marked completed without a Drive file" in caplog.text
    assert mf.read_data(m.path)["entries"]["v"]["status"] == mf.FAILED  # for every other command


def test_a_completed_entry_made_without_a_file_is_not_done(tmp_path):
    m = mf.Manifest(tmp_path / "x.json", "F")
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED))
    assert not m.is_done("v")


@pytest.mark.parametrize("schema", [999, mf.SCHEMA + 1, 0, -1, "1", 1.0, True, None])
def test_a_schema_this_version_does_not_know_is_refused(load, schema):
    with pytest.raises(mf.ManifestError, match="x.json is unreadable: its schema is"):
        load({"v": DONE}, schema=schema)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"video_id": "w"}, "entry v is about another video, w"),
        ({"status": "done"}, "entry v: unknown status 'done'"),
        ({"status": True}, "entry v: status is True, expected str"),
        ({"drive_file_id": 7}, "entry v: drive_file_id is 7, expected str"),
        ({"drive_file_id": None}, "entry v: drive_file_id is None, expected str"),
        ({"title": ["Talk"]}, "entry v: title is ['Talk'], expected str"),
        ({"word_count": "12"}, "entry v: word_count is '12', expected int"),
        ({"text_rules": True}, "entry v: text_rules is True, expected int"),
    ],
)
def test_a_damaged_entry_is_refused_by_name(load, change, why):
    with pytest.raises(mf.ManifestError) as stop:
        load({"u": {**DONE, "video_id": "u"}, "v": {**DONE, **change}}, schema=1)
    assert why in str(stop.value) and "Restore it from a backup" in str(stop.value)


def test_a_folder_id_that_is_not_text_is_refused(load):
    with pytest.raises(mf.ManifestError, match="folder_id is not text"):
        load({"v": DONE}, folder_id=["F"])


def test_manifests_of_earlier_versions_still_load(load):
    # Before the schema number and text_rules were recorded, and an entry
    # whose upload was interrupted before its formatting.
    pending = {**DONE, "video_id": "w", "status": "format_pending", "note": "formatting pending"}
    gone = {"video_id": "x", "status": "unavailable", "note": "private video"}
    m = load({"v": DONE, "w": pending, "x": gone})
    assert [m.is_done(v) for v in "vwx"] == [True, False, False]
    assert (m.get("w").status, m.get("w").drive_file_id) == (mf.FORMAT_PENDING, "d1")
    assert (m.get("v").text_rules, m.get("x").note) == (0, "private video")


def test_a_video_left_out_by_hand_stays_out(load):
    m = load({"v": {"video_id": "v", "status": "skipped", "note": "one word"}}, schema=1)
    assert m.is_done("v")
    m.save()
    again = mf.Manifest.load_or_new("F", "x.json")
    assert (again.is_done("v"), again.get("v").note) == (True, "one word")


def test_entries_from_before_provenance_load_and_keep_working(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    old = {"video_id": "v", "status": mf.COMPLETED, "drive_file_id": "d1", "word_count": 5}
    (tmp_path / "x.json").write_text(json.dumps({"folder_id": "F", "entries": {"v": old}}))
    m = mf.Manifest.load_or_new("F", "x.json")
    e = m.get("v")
    assert m.is_done("v") and (e.caption_kind, e.text_sha256, e.captions_fetched_at) == ("", "", "")
    e.caption_lang, e.caption_kind, e.text_sha256 = "en", "human", "ab" * 32
    m.save()
    again = mf.Manifest.load_or_new("F", "x.json").get("v")
    assert (again.caption_lang, again.caption_kind, again.text_sha256) == ("en", "human", "ab" * 32)
    assert json.loads((tmp_path / "x.json").read_text())["schema"] == 1


def test_a_provenance_field_of_the_wrong_type_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    row = {"video_id": "v", "status": mf.COMPLETED, "drive_file_id": "d1", "text_sha256": 5}
    (tmp_path / "x.json").write_text(json.dumps({"folder_id": "F", "entries": {"v": row}}))
    with pytest.raises(mf.ManifestError, match="text_sha256"):
        mf.Manifest.load_or_new("F", "x.json")
