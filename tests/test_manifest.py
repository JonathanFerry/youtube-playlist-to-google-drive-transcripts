"""Manifest state on disk."""

from __future__ import annotations

import pytest

from pipeline import manifest as mf


def test_folder_mismatch_refuses_to_run(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "BASE_DIR", tmp_path)
    m = mf.Manifest(tmp_path / "x.json", "FOLDER_A")
    m.record(mf.Entry(video_id="v", status=mf.COMPLETED))
    m.save()
    with pytest.raises(SystemExit):
        mf.Manifest.load_or_new("FOLDER_B", "x.json")
