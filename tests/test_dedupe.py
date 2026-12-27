"""Cleanup moves only verified copies of tracked transcripts to Trash."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from tests.fakes import FakeHttpError
from tests.support import (
    PLAYLIST,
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

    # -- failures and interruptions ----------------------------------------

    def three_copies(self):
        """A tracked transcript, two exact copies of it, and its manifest."""
        ids = [self.drive.add("Interview.txt", txt("Interview", A)) for _ in range(3)]
        return self.manifest([(A, ids[0])]), ids

    def unreadable(self, bad):
        real = dedupe.read_text

        def read(drive, fid, mime=""):
            if fid == bad:
                raise RuntimeError("download failed")
            return real(drive, fid, mime)

        return patch.object(dedupe, "read_text", side_effect=read)

    def test_a_copy_that_cannot_be_read_is_never_trashed(self):
        mpath, ids = self.three_copies()
        with self.unreadable(ids[1]):
            self.assertEqual(self.run_dedupe(mpath, "--apply"), 0)
        self.assertEqual(self.drive.trashed, [ids[2]])
        self.assertIn("(could not be read)", self.out.getvalue())

    def test_nothing_is_trashed_when_the_tracked_copy_cannot_be_read(self):
        # The copies may be the only readable ones left.
        mpath, ids = self.three_copies()
        with self.unreadable(ids[0]):
            self.assertEqual(self.run_dedupe(mpath, "--apply"), 0)
        self.assertEqual(self.drive.trashed, [])
        self.assertIn("(tracked copy could not be read)", self.out.getvalue())

    def test_copies_of_a_tracked_file_that_is_gone_are_kept(self):
        for _ in range(2):
            self.drive.add("Interview.txt", txt("Interview", A))
        mpath = self.manifest([(A, "deleted-in-drive")])
        self.assertEqual(self.run_dedupe(mpath, "--apply"), 0)
        self.assertEqual(self.drive.trashed, [])
        self.assertIn("has no tracked copy in this folder", self.out.getvalue())

    def test_a_copy_without_an_id_or_in_another_format_is_kept(self):
        d1 = self.drive.add("Interview.txt", txt("Interview", A))
        no_id = txt("Interview", A).replace(f"Video ID: {A}\n", "")
        self.drive.add("Interview.txt", no_id)
        self.drive.add("Interview.txt", txt("Interview", A), "text/markdown")
        self.assertEqual(self.run_dedupe(self.manifest([(A, d1)]), "--apply"), 0)
        self.assertEqual(self.drive.trashed, [])
        self.assertIn("no video ID in its header", self.out.getvalue())
        self.assertIn("has another name or format", self.out.getvalue())

    def test_files_moved_or_trashed_after_the_preview_are_skipped(self):
        real = dedupe.plan
        for which, change, why in (
            (1, {"parents": ["ELSEWHERE"]}, "no longer in the folder"),
            (0, {"trashed": True}, "the tracked copy is no longer in the folder"),
        ):
            with self.subTest(why):
                self.drive.store.clear()
                ids = [self.drive.add("Interview.txt", txt("Interview", A)) for _ in range(2)]
                mpath = self.manifest([(A, ids[0])])

                def plan_then_change(*args, ids=ids, which=which, change=change):
                    planned = real(*args)
                    self.drive.store[ids[which]].update(change)
                    return planned

                with patch.object(dedupe, "plan", side_effect=plan_then_change):
                    self.assertEqual(self.run_dedupe(mpath, "--apply"), 0)
                self.assertEqual(self.drive.trashed, [])
                self.assertIn(f"SKIPPED Interview.txt: {why}", self.out.getvalue())

    def test_a_failed_move_exits_4_and_the_next_run_finishes(self):
        mpath, ids = self.three_copies()
        refused = FakeHttpError(403, "Insufficient permissions")
        with patch.object(dedupe, "still_safe", side_effect=[refused, ""]):
            self.assertEqual(self.run_dedupe(mpath, "--apply"), 4)
        self.assertEqual(self.drive.trashed, [ids[2]])
        self.assertIn("trashed 1 of 2, FAILED 1", self.out.getvalue())
        self.assertEqual(self.run_dedupe(mpath, "--apply"), 0)
        self.assertEqual(self.drive.trashed, [ids[2], ids[1]])
        self.assertEqual([f["id"] for f in self.drive.live()], [ids[0]])

    def test_ctrl_c_part_way_releases_the_folder_and_keeps_the_tracked_copy(self):
        mpath, ids = self.three_copies()
        with (
            patch.object(dedupe, "still_safe", side_effect=["", KeyboardInterrupt()]),
            patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            self.assertEqual(self.run_dedupe(mpath, "--apply"), 130)
        self.assertIn("interrupted (Ctrl-C)", err.getvalue())
        self.assertEqual(self.drive.trashed, [ids[1]])
        self.assertEqual(self.run_dedupe(mpath, "--apply"), 0)  # not 3: the lock is gone
        self.assertEqual([f["id"] for f in self.drive.live()], [ids[0]])

    def test_an_unreadable_manifest_refuses(self):
        mpath, _ = self.three_copies()
        mpath.write_text("{cut off", encoding="utf-8")
        self.assertEqual(self.run_dedupe(mpath, "--apply"), 1)
        self.assertEqual(self.drive.trashed, [])

    def test_long_lists_say_how_much_is_not_shown(self):
        mpath, _ = self.three_copies()
        for _ in range(2):
            self.drive.add("Interview.txt", txt("Interview", A, "Edited by hand."))
        self.assertEqual(self.run_dedupe(mpath, "--show", "1"), 0)
        self.assertEqual(self.out.getvalue().count("... and 1 more"), 2)


class CleanupOfEveryJob(Base):
    """dedupe-all stops at the first job that fails, before touching the next."""

    JOB = '[[job]]\nname = "{0}"\nfolder_id = "FOLDER000{0}"\nplaylist_url = "{1}"\n'

    def setUp(self):
        super().setUp()
        self.jobs = self.root / "jobs.toml"
        self.enterContext(patch.object(dedupe_all, "JOBS_PATH", self.jobs))

    def run_all(self, codes, *args):
        results = [NS(returncode=c) for c in codes]
        with patch.object(dedupe_all.subprocess, "run", side_effect=results) as spawn:
            return self.cli(dedupe_all, *args), [c.args[0] for c in spawn.call_args_list]

    def test_a_failed_job_stops_the_ones_after_it(self):
        self.jobs.write_text("".join(self.JOB.format(n, PLAYLIST) for n in "123"), "utf-8")
        rc, started = self.run_all([0, 2], "--apply")
        self.assertEqual(rc, 2)  # the job's own exit status
        self.assertEqual([c[c.index("--manifest") + 1] for c in started], ["1.json", "2.json"])
        self.assertTrue(all("--apply" in c for c in started))

    def test_without_apply_no_job_is_told_to_apply(self):
        self.jobs.write_text(self.JOB.format(1, PLAYLIST), encoding="utf-8")
        rc, started = self.run_all([0])
        self.assertEqual((rc, len(started)), (0, 1))
        self.assertNotIn("--apply", started[0])

    def test_no_jobs_is_a_setup_problem(self):
        self.assertEqual(self.run_all([]), (1, []))
        self.assertIn("missing", self.out.getvalue())
        self.jobs.write_text("", encoding="utf-8")
        self.assertEqual(self.run_all([]), (1, []))
        self.assertIn("no jobs defined", self.out.getvalue())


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
