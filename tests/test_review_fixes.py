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
from types import SimpleNamespace as NS

import run
import run_queue
from pipeline import auth, config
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



BASE_CFG = ('[auth]\naccount = "home"\nemail = "me@example.com"\n'
            '[source]\nplaylist_url = "base-playlist"\n'
            '[destination]\nfolder_id = "BASEF"\nfile_format = "md"\n'
            '[behaviour]\nsync_renames = true\n')


class Queue(Base):
    """Review items 07 and 08: settings per job, never written to disk."""

    def setUp(self):
        super().setUp()
        self.cfgfile = self.root / "config.toml"
        self.cfgfile.write_text(BASE_CFG, encoding="utf-8")
        self.original = self.cfgfile.read_bytes()
        self.enterContext(patch.object(run_queue, "BASE", self.root))
        self.jobs = self.root / "jobs.toml"
        self.enterContext(patch.object(run_queue, "JOBS_PATH", self.jobs))

    def run_children(self, jobs_text, returncodes=None):
        self.jobs.write_text(jobs_text, encoding="utf-8")
        seen, codes = [], list(returncodes or [])

        def child(cmd, *a, **kw):
            args = run.argparse.ArgumentParser()
            for opt in ("--manifest", "--account", "--account-email", "--playlist-url",
                        "--folder-id", "--file-format"):
                args.add_argument(opt)
            args.add_argument("--apply", action="store_true")
            ns, _ = args.parse_known_args(cmd[3:])
            seen.append(ns)
            return NS(returncode=codes.pop(0) if codes else 0)
        with patch.object(run_queue.subprocess, "run", side_effect=child):
            rc = self.cli(run_queue, "--apply")
        return rc, seen

    def test_work_home_work(self):
        rc, seen = self.run_children(
            '[[job]]\nname = "One"\naccount = "work"\nemail = "w@example.com"\n'
            'folder_id = "F1"\nplaylist_url = "p1"\n'
            '[[job]]\nname = "Two"\nfolder_id = "F2"\nplaylist_url = "p2"\n'
            '[[job]]\nname = "Three"\naccount = "work"\nfolder_id = "F3"\nplaylist_url = "p3"\n')
        self.assertEqual(rc, 0)
        self.assertEqual([(s.account, s.account_email, s.folder_id, s.manifest, s.file_format)
                          for s in seen],
                         [("work", "w@example.com", "F1", "one.json", "md"),
                          ("home", "me@example.com", "F2", "two.json", "md"),
                          ("work", None, "F3", "three.json", "md")])
        self.assertEqual(self.cfgfile.read_bytes(), self.original)

    def test_config_unchanged_after_a_failed_job(self):
        rc, seen = self.run_children(
            '[[job]]\nname = "One"\naccount = "work"\nfolder_id = "F1"\nplaylist_url = "p1"\n'
            '[[job]]\nname = "Two"\nfolder_id = "F2"\nplaylist_url = "p2"\n', [2])
        self.assertEqual((rc, len(seen)), (2, 1))
        self.assertEqual(self.cfgfile.read_bytes(), self.original)

    def test_partial_job_does_not_stop_the_queue(self):
        rc, seen = self.run_children(
            '[[job]]\nname = "One"\nfolder_id = "F1"\nplaylist_url = "p1"\n'
            '[[job]]\nname = "Two"\nfolder_id = "F2"\nplaylist_url = "p2"\n', [4, 0])
        self.assertEqual((rc, len(seen)), (4, 2))

    def test_bad_jobs_are_refused_before_any_run(self):
        bad = {
            "duplicate name": '[[job]]\nname = "One"\nfolder_id = "F1"\nplaylist_url = "p"\n'
                              '[[job]]\nname = "one"\nfolder_id = "F2"\nplaylist_url = "p"\n',
            "shared folder": '[[job]]\nname = "One"\nfolder_id = "F1"\nplaylist_url = "p"\n'
                             '[[job]]\nname = "Two"\nfolder_id = "F1"\nplaylist_url = "p"\n',
            "token name": '[[job]]\nname = "token-work"\nfolder_id = "F1"\nplaylist_url = "p"\n',
            "path in name": '[[job]]\nname = "../x"\nfolder_id = "F1"\nplaylist_url = "p"\n',
            "missing folder": '[[job]]\nname = "One"\nplaylist_url = "p"\n',
            "unknown key": '[[job]]\nname = "One"\nfolder_id = "F1"\nplaylist_url = "p"\n'
                           'delete_removed = true\n',
        }
        for label, text in bad.items():
            with self.subTest(label):
                rc, seen = self.run_children(text)
                self.assertNotIn(rc, (0, None))
                self.assertEqual(seen, [])

    def test_malformed_config_stops_the_queue(self):
        self.cfgfile.write_text("[auth\n", encoding="utf-8")
        rc, seen = self.run_children('[[job]]\nname = "One"\nfolder_id = "F1"\nplaylist_url = "p"\n')
        self.assertNotIn(rc, (0, None))
        self.assertEqual(seen, [])


class ConfigValues(Base):
    def load(self, extra):
        path = self.root / "c.toml"
        path.write_text(BASE_CFG.replace("sync_renames = true\n", "") + extra, encoding="utf-8")
        return config.load(path)

    def test_real_booleans_load(self):
        self.assertFalse(self.load("").delete_removed)
        self.assertTrue(self.load("").sync_renames)
        self.assertFalse(self.load("sync_renames = false\n").sync_renames)

    def test_bad_values_stop(self):
        for extra in ('rate_limit_per_minute = "20"\n', "rate_limit_per_minute = 0\n",
                      "rate_limit_per_minute = true\n", "delete_removed = true\n",
                      'delete_removed = "no"\n'):
            with self.subTest(extra), self.assertRaises(SystemExit):
                self.load(extra)

    def test_overrides_do_not_touch_the_file(self):
        path = self.root / "c.toml"
        path.write_text(BASE_CFG, encoding="utf-8")
        cfg = config.load(path, account="work", folder_id="X")
        self.assertEqual((cfg.account, cfg.folder_id), ("work", "X"))
        self.assertEqual(path.read_text(encoding="utf-8"), BASE_CFG)


class Identity(Base):
    """A run that expects one email refuses a token for another."""

    def test_wrong_signed_in_account_refuses_before_writing(self):
        cfg = config.Config("p", "", "F", "txt", "work", False, True, 60,
                            account_email="someone.else@example.com")
        args = NS(manifest="m.json", limit=0, apply=True)
        with patch.object(run, "drive_service", return_value=self.drive), \
                patch.object(run, "docs_service", return_value=self.docs), \
                patch.object(run.fetch, "playlist") as listing:
            rc = run._run(args, cfg, False)
        self.assertEqual(rc, 1)
        listing.assert_not_called()
        self.assertEqual(self.drive.creates, 0)
        self.assertIn("REFUSING", self.out.getvalue())

    def test_profile_names_are_checked(self):
        for name in ("../x", "a b", ""):
            with self.subTest(name):
                if name:
                    with self.assertRaises(SystemExit):
                        auth.set_profile(name)
        auth._profile = None


if __name__ == "__main__":
    unittest.main()
