"""Manifest state on disk."""

from __future__ import annotations

import pytest

from yt2drive.pipeline import manifest as mf


def test_folder_mismatch_refuses_to_run(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    m = mf.Manifest(tmp_path / "x.json", "FOLDER_A")
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED))
    m.save()
    with pytest.raises(SystemExit):
        mf.Manifest.load_or_new("FOLDER_B", "x.json")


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
    with pytest.raises(SystemExit) as stop:
        mf.Manifest.load_or_new("F", "x.json")
    assert "x.json is unreadable" in str(stop.value.code)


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
