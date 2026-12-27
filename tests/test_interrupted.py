"""Runs that are cut short: Ctrl-C, a lost reply, a full disk, a lock that changes hands.

Each test stops something part way and then runs it again: no video may be
uploaded twice, no record lost, and no lock left behind.
"""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import pytest

from tests.fakes import DOC_MIME, FakeHttpError
from tests.support import VTT, A, B, Base, C, txt
from tests.test_sync import SyncFixture
from yt2drive import sync as run
from yt2drive.pipeline import drive as drive_mod
from yt2drive.pipeline import fetch, lock
from yt2drive.pipeline import manifest as mf
from yt2drive.tools import convert_to_markdown, export

posix_only = pytest.mark.skipif(os.name != "posix", reason="Windows cannot remove an open file")


class InterruptedSync(SyncFixture):
    def main(self, file_format="txt", *args):
        with (
            patch.object(run, "load_config", return_value=self.cfg(file_format)),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            return self.cli(run, "--manifest", "m.json", *args)

    def test_ctrl_c_between_the_upload_and_its_record_does_not_upload_twice(self):
        real = drive_mod.upload_document

        def create_then_ctrl_c(*args, **kwargs):
            real(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(drive_mod, "upload_document", side_effect=create_then_ctrl_c):
            self.assertEqual(self.main("txt", "--apply"), 130)
        self.assertEqual(self.drive.creates, 1)
        self.assertEqual(self.main("txt", "--apply"), 0)
        self.assertEqual(self.drive.creates, 1)  # the first file was found, not made again
        self.assertEqual(self.row()["drive_file_id"], self.drive.live()[0]["id"])

    def test_ctrl_c_while_a_doc_is_styled_keeps_the_file_and_styles_it_next_time(self):
        with patch.object(drive_mod, "apply_typography", side_effect=KeyboardInterrupt):
            self.assertEqual(self.main("gdoc", "--apply"), 130)
        self.assertEqual(self.row()["status"], mf.FORMAT_PENDING)
        self.assertEqual(self.main("gdoc", "--apply"), 0)
        self.assertEqual((self.row()["status"], self.drive.creates), (mf.COMPLETED, 1))
        self.assertEqual(len(self.docs.batches), 1)

    def test_a_last_save_that_fails_is_reported_and_loses_nothing(self):
        real, saves = mf.Manifest.save, []

        def save(manifest):
            saves.append(1)
            if len(saves) == fail_at:
                raise mf.ManifestSaveError("could not save m.json: disk full")
            real(manifest)

        # Count the saves of a good run, then fail the last one of another.
        fail_at = 0
        with patch.object(mf.Manifest, "save", save):
            self.assertEqual(self.main("txt", "--apply"), 0)
            fail_at, saves[:] = len(saves), []
            self.videos.append(fetch.Video(B, "Second"))
            self.assertEqual(self.main("txt", "--apply"), run.EXIT_UNSAVED)
        self.assertIn("MANIFEST NOT SAVED", self.out.getvalue())
        self.assertEqual(self.main("txt", "--apply"), 0)
        self.assertEqual(self.drive.creates, 2)

    def test_a_dry_run_needs_no_lock_and_leaves_the_running_one_alone(self):
        with lock.FolderLock("F", "another run"):
            self.assertEqual(self.main("txt"), 0)
            self.assertEqual(self.main("txt", "--apply"), run.EXIT_LOCKED)
            self.assertTrue(lock._lock_path("F").exists())
        self.assertEqual(self.drive.creates, 0)

    def test_captions_without_words_are_not_uploaded_and_are_tried_again(self):
        with patch.object(run.fetch, "captions", return_value="WEBVTT\n\n"):
            self.assertEqual(self.main("txt", "--apply"), 0)
        self.assertEqual((self.row()["status"], self.drive.creates), (mf.NO_CAPTIONS, 0))
        self.assertEqual(self.main("txt", "--apply"), 0)
        self.assertEqual((self.row()["status"], self.drive.creates), (mf.COMPLETED, 1))

    def test_a_renamed_doc_whose_header_was_edited_keeps_the_edit(self):
        self.assertEqual(self.main("gdoc", "--apply"), 0)
        doc = self.drive.live()[0]
        self.drive.store[doc["id"]]["content"] = "My own heading\n" + VTT
        self.videos[:] = [fetch.Video(A, "New title")]
        self.assertEqual(self.main("gdoc", "--apply"), 0)
        doc = self.drive.store[doc["id"]]
        self.assertEqual((doc["name"], doc["content"]), ("New title", "My own heading\n" + VTT))
        self.assertIn("header Title line was not the expected text", self.out.getvalue())


class InterruptedTools(Base):
    """export and convert-to-markdown go on from where they stopped."""

    def setUp(self):
        super().setUp()
        for mod in (export, convert_to_markdown):
            self.enterContext(patch.object(mod, "drive_service", return_value=self.drive))
            self.enterContext(patch.object(mod, "STATE_DIR", self.root))
        self.enterContext(patch("sys.stderr", new_callable=io.StringIO))
        self.ids = {
            v: self.drive.add(f"T{n}.txt", txt(f"T{n}", v)) for n, v in enumerate((A, B, C))
        }
        self.manifest(self.ids.items(), name="manifest.json")

    def test_export_resumes_after_ctrl_c_in_the_middle_of_a_write(self):
        out = self.root / "out"
        args = ("--manifest", "manifest.json", "--out", out, "--apply")
        real, moves = os.replace, []

        def replace(src, dst):
            moves.append(dst)
            if len(moves) == 2:
                raise KeyboardInterrupt
            real(src, dst)

        with patch.object(export.os, "replace", replace):
            self.assertEqual(self.cli(export, *args), 130)
        first = {p.name: p.stat().st_mtime_ns for p in out.iterdir()}
        self.assertEqual(len(first), 1)  # no half-written or .part file
        self.assertEqual(self.cli(export, *args), 0)
        self.assertEqual(len(list(out.iterdir())), 3)
        for name, stamp in first.items():
            self.assertEqual((out / name).stat().st_mtime_ns, stamp)  # not written again
        self.assertIn("skipped : 1 (already present)", self.out.getvalue())

    def test_convert_resumes_after_ctrl_c_without_touching_finished_files(self):
        real, writes = convert_to_markdown.replace_content, []

        def write(drive, fid, *rest):
            writes.append(fid)
            if len(writes) == 2:
                raise KeyboardInterrupt
            real(drive, fid, *rest)

        cfg = type("Cfg", (), dict(folder_id="F", playlist_url="p", account="home"))
        with (
            patch.object(convert_to_markdown, "CONFIG_DIR", self.root),
            patch.object(convert_to_markdown.config_mod, "load", return_value=cfg),
            patch.object(convert_to_markdown, "replace_content", write),
        ):
            self.assertEqual(self.cli(convert_to_markdown, "--apply"), 130)
            self.assertEqual(self.cli(convert_to_markdown, "--apply"), 0)
        self.assertEqual(len(writes), 4)  # three files, and the interrupted one again
        self.assertEqual({f["mimeType"] for f in self.drive.live()}, {"text/markdown"})
        self.assertEqual({f["id"] for f in self.drive.live()}, set(self.ids.values()))


class CreateRetries(Base):
    """An upload whose outcome is unknown is looked for before it is repeated."""

    def upload(self, **kwargs):
        return drive_mod.upload_document(self.drive, "F", "T", "text", **kwargs)

    def test_a_tagged_upload_is_repeated_only_when_nothing_was_created(self):
        self.drive.fail_create = 1
        self.assertEqual(self.upload(video_id=A), self.drive.live()[0]["id"])
        self.drive.fail_create_after_commit = 1
        self.upload(video_id=B)
        self.assertEqual(self.drive.creates, 2)

    def test_an_untagged_upload_uses_the_plain_retry(self):
        self.drive.fail_create = 1
        fid = self.upload()
        self.assertEqual(self.drive.store[fid]["appProperties"], {})
        self.drive.faults["create"] = [FakeHttpError(403, "Insufficient permissions")]
        with self.assertRaises(FakeHttpError):
            self.upload()
        self.assertEqual(self.drive.creates, 1)

    def test_an_empty_doc_is_not_sent_a_range_the_docs_api_rejects(self):
        fid = self.drive.add("Empty", "", DOC_MIME)
        drive_mod.apply_typography(self.docs, fid)
        self.assertEqual(self.docs.batches, [])


class LockChangesHands(unittest.TestCase):
    """The file at the lock's path is the lock; a lock on an old file guards nothing."""

    def setUp(self):
        import tempfile
        from pathlib import Path

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(lock, "LOCK_DIR", tmp / ".locks"))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.path = lock._lock_path("F")

    @posix_only
    def test_a_file_removed_or_replaced_before_the_lock_was_taken_is_not_trusted(self):
        real = lock._try_lock
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                calls = []

                def try_lock(fd, calls=calls, replaced=replaced):
                    calls.append(fd)
                    if len(calls) == 1:  # the last holder leaves just now
                        self.path.unlink()
                        if replaced:
                            self.path.write_text("{}")
                    return real(fd)

                with patch.object(lock, "_try_lock", try_lock), lock.FolderLock("F", "waiter"):
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(json.loads(self.path.read_text())["label"], "waiter")
                    with self.assertRaises(lock.AlreadyRunning), lock.FolderLock("F", "third"):
                        pass

    def test_a_failure_to_release_never_hides_the_runs_own_error(self):
        with (
            patch.object(lock, "_unlock", side_effect=OSError("I/O error")),
            patch.object(type(self.path), "unlink", side_effect=PermissionError("busy")),
            self.assertRaisesRegex(RuntimeError, "the real problem"),
            lock.FolderLock("F", "job"),
        ):
            raise RuntimeError("the real problem")

    def test_a_lock_file_cut_short_by_a_crash_does_not_block(self):
        self.path.write_text('{"pid": 12', encoding="utf-8")
        with lock.FolderLock("F", "next"):
            self.assertEqual(json.loads(self.path.read_text())["label"], "next")

    @posix_only
    def test_another_users_process_counts_as_running(self):
        with patch.object(lock.os, "kill", side_effect=PermissionError):
            self.assertTrue(lock._pid_alive(1))
