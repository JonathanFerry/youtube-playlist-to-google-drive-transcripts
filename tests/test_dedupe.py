"""Cleanup moves only verified copies of tracked transcripts to Trash."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from tests.support import (
    A,
    B,
    Base,
    MockedServices,
    txt,
)
from yt2drive.pipeline import auth, lock
from yt2drive.tools import (
    dedupe,
    dedupe_all,
)


class Cleanup(Base):
    """Only a verified copy of a tracked file may be trashed."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(dedupe, "drive_service", return_value=self.drive))
        self.enterContext(patch.object(dedupe, "STATE_DIR", self.root))

    def run_dedupe(self, mpath, *extra):
        return self.cli(dedupe, "--manifest", mpath, "--folder-id", "F", *extra)

    def test_wrong_account_is_refused(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        self.drive.add("Interview.txt", txt("Interview", A))
        mpath = self.manifest([(A, d1)])
        rc = self.run_dedupe(mpath, "--apply", "--account-email", "Other@Example.com")
        self.assertEqual(rc, 1)  # refused: 1, never 2 ("try again later")
        self.assertIn("signed in as tester@example.com", self.out.getvalue())
        self.assertEqual(self.drive.trashed, [])
        # The right account, given or from config.toml, is let through.
        self.assertEqual(
            self.run_dedupe(mpath, "--apply", "--account-email", "tester@example.com"), 0
        )
        self.assertEqual(len(self.drive.trashed), 1)

    def test_configured_email_applies_to_the_configured_profile(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        self.drive.add("Interview.txt", txt("Interview", A))
        mpath = self.manifest([(A, d1)])
        (self.root / "config.toml").write_text(
            '[auth]\naccount = "home"\nemail = "someone@example.com"\n', encoding="utf-8"
        )
        self.assertEqual(self.run_dedupe(mpath, "--apply"), 1)
        auth._profile = None
        self.assertEqual(self.run_dedupe(mpath, "--apply", "--account", "home"), 1)
        auth._profile = None
        # Another profile does not inherit the configured email.
        self.assertEqual(self.run_dedupe(mpath, "--apply", "--account", "work"), 0)
        self.assertEqual(len(self.drive.trashed), 1)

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
        self.drive.add("Interview.txt", txt("Interview", B))  # untracked video
        self.run_dedupe(self.manifest([(A, d1)]), "--apply")
        self.assertEqual(self.drive.trashed, [])

    def test_one_video_under_two_titles_is_not_grouped(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        self.drive.add("Renamed.txt", txt("Renamed", A))
        self.run_dedupe(self.manifest([(A, d1)]), "--apply")
        self.assertEqual(self.drive.trashed, [])

    def test_refuses_while_a_run_holds_the_folder(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        self.drive.add("Interview.txt", txt("Interview", A))
        with lock.FolderLock("F", "a running sync"):
            self.assertEqual(self.run_dedupe(self.manifest([(A, d1)]), "--apply"), 3)
        self.assertEqual(self.drive.trashed, [])

    def test_missing_manifest_refuses(self):
        self.assertEqual(self.run_dedupe(self.root / "none.json", "--apply"), 1)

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

    def test_tracked_copy_changed_after_preview_is_skipped(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        self.drive.add("Interview.txt", txt("Interview", A))
        real_still_safe = dedupe.still_safe

        def edit_keeper_then_check(drive, doc, keeper, folder):
            drive.files().update(fileId=d1, body={"name": "Interview.txt"}).execute()
            return real_still_safe(drive, doc, keeper, folder)

        with patch.object(dedupe, "still_safe", edit_keeper_then_check):
            self.run_dedupe(self.manifest([(A, d1)]), "--apply")
        self.assertEqual(self.drive.trashed, [])
        self.assertIn("the tracked copy changed since the preview", self.out.getvalue())


class CleanupWithMockedDrive(MockedServices):
    """Cleanup checks against a mocked Drive."""

    def test_same_title_different_video_ids(self):
        self.prepare((A, B))
        self.add_file()
        self.add_file("d2")
        with patch.object(dedupe, "list_docs", return_value=self.files):
            self.cli(dedupe, "--manifest", self.mc, "--folder-id", "F", "--apply")
        self.api.update.assert_not_called()

    def test_cleanup_refuses_wrong_folder(self):
        self.prepare(folder="OTHER")
        with patch.object(dedupe, "list_docs", return_value=[]):
            rc = self.cli(dedupe, "--manifest", self.mc, "--folder-id", "F", "--apply")
        self.assertNotEqual(rc, 0)

    def test_batch_cleanup_targets_real_script(self):
        jobs = self.root / "jobs.toml"
        jobs.write_text(
            '[[job]]\nname = "A"\nfolder_id = "FOLDER0001"\n'
            'playlist_url = "https://www.youtube.com/playlist?list=PL"\n',
            encoding="utf-8",
        )
        with (
            patch.object(dedupe_all, "JOBS_PATH", jobs),
            patch.object(dedupe_all.subprocess, "run", return_value=NS(returncode=0)) as spawn,
        ):
            self.cli(dedupe_all)
        cmd = spawn.call_args.args[0]
        self.assertTrue(
            str(Path(dedupe.__file__).resolve()) in cmd or "yt2drive.tools.dedupe" in cmd, cmd
        )
        self.assertNotIn("--account-email", cmd)

    def test_batch_cleanup_passes_each_jobs_email(self):
        jobs = self.root / "jobs.toml"
        jobs.write_text(
            '[[job]]\nname = "A"\nfolder_id = "FOLDER0001"\naccount = "work"\n'
            'email = "me@work.example"\n'
            'playlist_url = "https://www.youtube.com/playlist?list=PL"\n',
            encoding="utf-8",
        )
        with (
            patch.object(dedupe_all, "JOBS_PATH", jobs),
            patch.object(dedupe_all.subprocess, "run", return_value=NS(returncode=0)) as spawn,
        ):
            self.cli(dedupe_all)
        cmd = spawn.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--account") + 1], "work")
        self.assertEqual(cmd[cmd.index("--account-email") + 1], "me@work.example")
