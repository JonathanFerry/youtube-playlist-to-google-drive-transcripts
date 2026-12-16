"""Behaviour tests added with the fixes for the 15 Dec 2026 review.

Complements tests/test_archive_review.py (the reviewer's cases) with the
other half of each fix: what must still work, and the edge cases the
review listed. Everything runs against tests/fakes.py; no network.

    python -m unittest tests.test_review_fixes -v
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import format as fmt
from pipeline import manifest as mf
from tests.fakes import FakeDrive, FakeDocs, DOC_MIME
from tools import bootstrap, dedupe

A, B, C = "a1234567890", "b1234567890", "c1234567890"


def txt(title, vid, body="Hello there.", builder=fmt.build_document):
    return builder(title, vid, body, fmt.SOURCE_CAPTIONS)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.drive = FakeDrive()
        self.docs = FakeDocs(self.drive)
        self.enterContext(patch.object(mf, "BASE_DIR", self.root))

    def manifest(self, rows, folder="F", name="m.json"):
        m = mf.Manifest(self.root / name, folder)
        for vid, fid in rows:
            m.record(mf.Entry(vid, mf.COMPLETED, "Interview", fid))
        m.save()
        return self.root / name

    def cli(self, mod, *args):
        with patch.object(sys, "argv", [mod.__name__, *map(str, args)]):
            try:
                return mod.main()
            except SystemExit as exc:
                return exc.code


class Cleanup(Base):
    """Review item 01: only a verified copy of a tracked file may be trashed."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(dedupe, "drive_service", return_value=self.drive))
        self.enterContext(patch.object(dedupe, "BASE", self.root))

    def run_dedupe(self, mpath, *extra):
        return self.cli(dedupe, "--manifest", mpath, "--folder-id", "F", *extra)

    def test_identical_untracked_copy_is_trashed(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        d2 = self.drive.add("Interview.txt", txt("Interview", A))
        mpath = self.manifest([(A, d1)])
        self.assertEqual(self.run_dedupe(mpath, "--apply"), 0)
        self.assertEqual(self.drive.trashed, [d2])
        # Repeating the plan leaves the survivor alone.
        self.assertEqual(self.run_dedupe(mpath, "--apply"), 0)
        self.assertEqual(self.drive.trashed, [d2])

    def test_preview_trashes_nothing(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        self.drive.add("Interview.txt", txt("Interview", A))
        self.assertEqual(self.run_dedupe(self.manifest([(A, d1)])), 0)
        self.assertEqual(self.drive.trashed, [])

    def test_edited_copy_is_kept(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        self.drive.add("Interview.txt", txt("Interview", A, "Hello there, edited."))
        self.run_dedupe(self.manifest([(A, d1)]), "--apply")
        self.assertEqual(self.drive.trashed, [])
        self.assertIn("may hold edits", self.out.getvalue())

    def test_unrelated_same_name_file_is_kept(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        self.drive.add("Interview.txt", "my own notes about the interview")
        self.drive.add("Interview.txt", txt("Interview", B))      # untracked video
        self.run_dedupe(self.manifest([(A, d1)]), "--apply")
        self.assertEqual(self.drive.trashed, [])

    def test_one_video_under_two_titles_is_not_grouped(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        self.drive.add("Renamed.txt", txt("Renamed", A))
        self.run_dedupe(self.manifest([(A, d1)]), "--apply")
        self.assertEqual(self.drive.trashed, [])

    def test_missing_manifest_refuses(self):
        self.assertEqual(self.run_dedupe(self.root / "none.json", "--apply"), 2)

    def test_file_changed_after_preview_is_skipped(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        d2 = self.drive.add("Interview.txt", txt("Interview", A))
        real_still_safe = dedupe.still_safe

        def edit_then_check(drive, doc, keeper, folder):
            drive.files().update(fileId=d2, body={"name": "Interview.txt"}).execute()
            return real_still_safe(drive, doc, keeper, folder)
        with patch.object(dedupe, "still_safe", edit_then_check):
            self.run_dedupe(self.manifest([(A, d1)]), "--apply")
        self.assertEqual(self.drive.trashed, [])
        self.assertIn("changed since the preview", self.out.getvalue())


class Bootstrap(Base):
    """Review item 02: adopt only complete, self-consistent transcripts."""

    def setUp(self):
        super().setUp()
        for name in ("drive_service",):
            self.enterContext(patch.object(bootstrap, name, return_value=self.drive))
        self.enterContext(patch.object(bootstrap, "docs_service", return_value=self.docs))
        cfg = type("Cfg", (), dict(folder_id="F", playlist_url="p", cookies_from_browser=""))
        self.enterContext(patch.object(bootstrap.config_mod, "load", return_value=cfg))
        self.titles = {}
        self.enterContext(patch.object(bootstrap, "playlist_titles",
                                       side_effect=lambda *a: self.titles))

    def entries(self, name="manifest.json"):
        return json.loads((self.root / name).read_text())["entries"]

    def test_transcripts_in_every_format_are_adopted(self):
        a = self.drive.add("One.txt", txt("One", A))
        b = self.drive.add("Two.md", txt("Two", B, builder=fmt.build_markdown), "text/markdown")
        c = self.drive.add("Three", txt("Three", C), DOC_MIME)
        self.cli(bootstrap, "--apply")
        got = {vid: e["drive_file_id"] for vid, e in self.entries().items()}
        self.assertEqual(got, {A: a, B: b, C: c})
        self.assertEqual(self.entries()[A]["word_count"], 2)

    def test_header_without_body_is_not_adopted(self):
        self.drive.add("One.txt", txt("One", A, body=""))
        self.cli(bootstrap, "--apply")
        self.assertEqual(self.entries(), {})

    def test_url_must_match_id(self):
        self.drive.add("One.txt", txt("One", A).replace(f"v={A}", f"v={B}"))
        self.cli(bootstrap, "--apply")
        self.assertEqual(self.entries(), {})

    def test_wrong_word_count_is_not_adopted(self):
        self.drive.add("One.txt", txt("One", A).replace("Words: 2", "Words: 9"))
        self.cli(bootstrap, "--apply")
        self.assertEqual(self.entries(), {})

    def test_title_match_is_only_suggested(self):
        bad = txt("One", A).replace(f"Video ID: {A}", "Video ID: 1234567890") \
                           .replace(f"v={A}", "v=1234567890")
        self.drive.add("One.txt", bad)
        self.titles = {"one": A}
        self.cli(bootstrap, "--apply")
        self.assertEqual(self.entries(), {})
        self.assertIn("suggested only", self.out.getvalue())
        self.cli(bootstrap, "--apply", "--accept-title-matches")
        self.assertIn(A, self.entries())

    def test_existing_record_is_kept(self):
        self.manifest([(A, "orig")], name="manifest.json")
        self.drive.add("One.txt", txt("One", A))
        self.cli(bootstrap, "--apply")
        self.assertEqual(self.entries()[A]["drive_file_id"], "orig")


if __name__ == "__main__":
    unittest.main()
