"""The sync run (yt2drive.sync): one file per video, accurate results and exit codes."""

from __future__ import annotations

import errno
import io
import json
from types import SimpleNamespace as NS
from unittest.mock import patch

from tests import fakes
from tests.fakes import DOC_MIME, FakeHttpError
from tests.support import (
    VTT,
    A,
    B,
    Base,
    MockedServices,
    txt,
)
from yt2drive import sync as run
from yt2drive.pipeline import config, drive, fetch, resilience
from yt2drive.pipeline import drive as drive_mod
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import manifest as mf


class SyncFixture(Base):
    """sync against the in-memory Drive, with YouTube patched out."""

    def setUp(self):
        super().setUp()
        self.videos = [fetch.Video(A, "Interview")]
        for target, value in ((run, "drive_service"), (run, "docs_service")):
            self.enterContext(
                patch.object(
                    target, value, return_value=self.drive if "drive" in value else self.docs
                )
            )
        self.enterContext(patch.object(run.time, "sleep"))
        self.enterContext(patch.object(drive_mod.time, "sleep"))
        self.enterContext(
            patch.object(run.fetch, "playlist", side_effect=lambda *a: list(self.videos))
        )
        self.enterContext(patch.object(run.fetch, "captions", return_value=VTT))
        self.args = NS(manifest="m.json", limit=0, apply=True)

    def cfg(self, file_format="gdoc"):
        return config.Config("p", "", "F", file_format, "home", False, True, 60)

    def row(self, vid=A):
        return json.loads((self.root / "m.json").read_text())["entries"][vid]


class Sync(SyncFixture):
    """One file per video, accurate results."""

    def test_sync_returns_a_result(self):
        self.videos.append(fetch.Video(B, "Second"))
        result = run.sync(self.args, self.cfg("txt"), False)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(sorted(e.video_id for e in result.processed), [A, B])
        self.assertEqual((result.todo, result.reached, result.failed), (2, 2, []))

    def test_dry_run_result_writes_nothing(self):
        self.videos.append(fetch.Video(B, "Second"))
        with patch.object(run.time, "sleep") as sleep:
            result = run.sync(self.args, self.cfg("txt"), True)
        self.assertEqual((result.exit_code, len(result.processed)), (0, 0))
        self.assertEqual([e.video_id for e in result.planned], [A, B])
        self.assertIn("Would fetch and upload : 2", self.out.getvalue())
        run.fetch.captions.assert_not_called()
        sleep.assert_not_called()
        self.assertFalse((self.root / "m.json").exists())
        self.assertEqual(self.drive.creates, 0)

    def test_dry_run_with_fetch_downloads_captions(self):
        self.videos.append(fetch.Video(B, "Second"))
        args = NS(manifest="m.json", limit=0, apply=False, fetch=True)
        with patch.object(run.time, "sleep") as sleep:
            result = run.sync(args, self.cfg("txt"), True)
        self.assertEqual((result.exit_code, len(result.processed)), (0, 2))
        self.assertEqual(run.fetch.captions.call_count, 2)
        self.assertEqual(sleep.call_count, 1)  # between the two videos, not after the last
        self.assertFalse((self.root / "m.json").exists())
        self.assertEqual(self.drive.creates, 0)

    def test_dry_run_lists_renames_without_making_them(self):
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.videos[0] = fetch.Video(A, "Interview, renamed")
        result = run.sync(self.args, self.cfg("txt"), True)
        self.assertEqual(result.renamed, [("Interview", "Interview, renamed")])
        self.assertIn("Would rename", self.out.getvalue())
        self.assertEqual(self.drive.store[self.row()["drive_file_id"]]["name"], "Interview.txt")
        self.assertEqual(self.row()["title"], "Interview")

    def write(self, schema=1, **entry):
        row = {"video_id": A, "status": "completed", "title": "Interview", **entry}
        data = {"schema": schema, "folder_id": "F", "entries": {A: row}}
        (self.root / "m.json").write_text(json.dumps(data))

    def test_a_video_marked_completed_without_a_file_is_done_again(self):
        self.write(drive_file_id="")
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.assertEqual(self.drive.creates, 1)
        self.assertEqual(self.row()["drive_file_id"], self.drive.live()[0]["id"])
        self.assertEqual((self.row()["status"], self.row()["note"]), ("completed", ""))

    def test_a_completed_entry_that_lost_its_file_id_finds_the_file_again(self):
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        fid = self.row()["drive_file_id"]
        self.write(drive_file_id="")
        run.fetch.captions.reset_mock()
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.assertEqual((self.drive.creates, self.row()["drive_file_id"]), (1, fid))
        run.fetch.captions.assert_not_called()

    def test_a_manifest_of_a_newer_version_stops_the_run_untouched(self):
        self.write(schema=999, drive_file_id="")
        before = (self.root / "m.json").read_bytes()
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_UNUSABLE)
        self.assertIn("update yt2drive", self.out.getvalue())
        self.assertEqual((self.root / "m.json").read_bytes(), before)
        self.assertEqual(self.drive.creates, 0)
        run.fetch.captions.assert_not_called()

    def test_a_skipped_video_is_never_fetched(self):
        self.write(status="skipped", note="left out by hand")
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        run.fetch.captions.assert_not_called()
        self.assertEqual((self.drive.creates, self.row()["status"]), (0, "skipped"))

    def test_dropped_connections_are_retried(self):
        self.drive.faults = {
            "get": [ConnectionResetError(54, "reset")],
            "list": [TimeoutError("timed out")],
        }
        result = run.sync(self.args, self.cfg("txt"), False)
        self.assertEqual((result.exit_code, len(result.processed)), (0, 1))

    def test_folder_that_cannot_be_read_stops_cleanly(self):
        self.drive.faults = {"get": [ConnectionResetError(54, "reset")] * 5}
        # A network failure is temporary: exit 2, for a later run to retry.
        self.assertEqual(run.sync(self.args, self.cfg("txt"), False).exit_code, run.EXIT_STOPPED)
        self.assertIn("could not read the Drive folder", self.out.getvalue())
        self.assertEqual(self.drive.creates, 0)

    def test_folder_listing_that_fails_stops_cleanly(self):
        self.drive.faults = {"list": [ConnectionResetError(54, "reset")] * 5}
        # A network failure is temporary: exit 2, for a later run to retry.
        self.assertEqual(run.sync(self.args, self.cfg("txt"), False).exit_code, run.EXIT_STOPPED)
        self.assertIn("could not list the Drive folder", self.out.getvalue())
        self.assertEqual(self.drive.creates, 0)

    def test_throttled_playlist_listing_stops_the_run(self):
        for exc in (fetch.RateLimited("throttled"), fetch.FetchFailed("offline")):
            with patch.object(run.fetch, "playlist", side_effect=exc):
                result = run.sync(self.args, self.cfg("txt"), False)
            self.assertEqual(result.exit_code, run.EXIT_STOPPED)
        self.assertEqual(self.drive.creates, 0)

    def test_create_that_committed_before_failing_is_found(self):
        self.drive.fail_create_after_commit = 1
        self.assertEqual(run._run(self.args, self.cfg(), False), 0)
        self.assertEqual((self.drive.creates, len(self.drive.live())), (1, 1))
        self.assertEqual(self.row()["status"], "completed")
        self.assertEqual(self.row()["drive_file_id"], self.drive.live()[0]["id"])
        self.assertEqual(len(self.docs.batches), 1)

    def test_style_failure_then_rerun_styles_the_same_file(self):
        self.docs.fail_style = 1
        self.assertEqual(run._run(self.args, self.cfg(), False), 4)
        first = self.row()
        self.assertEqual(first["status"], "format_pending")
        self.assertEqual(run._run(self.args, self.cfg(), False), 0)
        self.assertEqual(self.drive.creates, 1)
        self.assertEqual(self.row()["drive_file_id"], first["drive_file_id"])
        self.assertEqual(self.row()["status"], "completed")
        self.assertEqual([d for d, _ in self.docs.batches], [first["drive_file_id"]])

    def test_style_range_stops_before_the_final_newline(self):
        self.assertEqual(run._run(self.args, self.cfg(), False), 0)
        fid, requests = self.docs.batches[0]
        end = self.docs.documents().get(documentId=fid).execute()["body"]["content"][-1]["endIndex"]
        span = requests[0]["updateTextStyle"]["range"]
        self.assertEqual((span["startIndex"], span["endIndex"]), (1, end - 1))

    def test_file_created_by_an_interrupted_run_is_adopted(self):
        fid = self.drive.add(
            "Interview.txt",
            txt("Interview", A, "One small step."),
            props={drive_mod.APP_VIDEO_KEY: A},
        )
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.assertEqual(self.drive.creates, 0)
        self.assertEqual((self.row()["drive_file_id"], self.row()["word_count"]), (fid, 3))

    def test_adopted_file_follows_a_later_rename(self):
        # The upload landed but its manifest entry was never saved, and the
        # video was renamed on YouTube before the next run adopted the file.
        cases = {
            "txt": ("Old title.txt", "text/plain", fmt.build_document),
            "md": ("Old title.md", "text/markdown", fmt.build_markdown),
            "gdoc": ("Old title", DOC_MIME, fmt.build_document),
        }
        self.videos[0] = fetch.Video(A, "New title")
        for file_format, (name, mime, builder) in cases.items():
            with self.subTest(file_format):
                (self.root / "m.json").unlink(missing_ok=True)
                self.drive.store.clear()
                fid = self.drive.add(
                    name,
                    txt("Old title", A, "One small step.", builder),
                    mime,
                    props={drive_mod.APP_VIDEO_KEY: A},
                )
                # The fake Docs API keeps a Doc as one paragraph, so the
                # Doc's header edit is checked by what it was asked to do.
                with patch.object(
                    run.drive_mod, "update_title_line", return_value=True
                ) as title_line:
                    self.assertEqual(run._run(self.args, self.cfg(file_format), False), 0)
                self.assertEqual(self.drive.creates, 0)
                f = self.drive.store[fid]
                self.assertEqual(f["name"], drive_mod.file_name("New title", file_format))
                if file_format == "gdoc":
                    title_line.assert_called_once_with(self.docs, fid, "Old title", "New title")
                else:
                    self.assertEqual(fmt.parse_header(f["content"])["Title"], "New title")
                self.assertEqual(
                    (self.row()["drive_file_id"], self.row()["title"]), (fid, "New title")
                )

    def test_adopted_file_is_renamed_even_when_its_header_cannot_be_read(self):
        # As above, but reading the adopted file fails (retries exhausted).
        # Its title is then taken from its name, so the rename still happens.
        cases = {
            "txt": ("Old title.txt", "text/plain", fmt.build_document),
            "md": ("Old title.md", "text/markdown", fmt.build_markdown),
            "gdoc": ("Old title", DOC_MIME, fmt.build_document),
        }
        self.videos[0] = fetch.Video(A, "New title")
        real_read = drive_mod.read_text
        for file_format, (name, mime, builder) in cases.items():
            with self.subTest(file_format):
                (self.root / "m.json").unlink(missing_ok=True)
                self.drive.store.clear()
                fid = self.drive.add(
                    name,
                    txt("Old title", A, "One small step.", builder),
                    mime,
                    props={drive_mod.APP_VIDEO_KEY: A},
                )
                reads = [FakeHttpError(500, "backend")]

                def flaky_read(*a, **k):
                    if reads:
                        raise reads.pop()
                    return real_read(*a, **k)

                with (
                    patch.object(run.drive_mod, "read_text", side_effect=flaky_read),
                    patch.object(run.drive_mod, "update_title_line", return_value=True) as line,
                ):
                    self.assertEqual(run._run(self.args, self.cfg(file_format), False), 0)
                    self.assertEqual(run._run(self.args, self.cfg(file_format), False), 0)
                self.assertEqual(self.drive.creates, 0)
                f = self.drive.store[fid]
                self.assertEqual(f["name"], drive_mod.file_name("New title", file_format))
                if file_format == "gdoc":
                    line.assert_called_once_with(self.docs, fid, "Old title", "New title")
                else:
                    self.assertEqual(fmt.parse_header(f["content"])["Title"], "New title")
                self.assertEqual(self.row()["title"], "New title")

    def test_title_from_name(self):
        self.assertEqual(run.title_from_name("A.txt", "text/plain"), "A")
        self.assertEqual(run.title_from_name("A.md", "text/markdown"), "A")
        self.assertEqual(run.title_from_name("Vol. 2", "text/markdown"), "Vol. 2")
        # A title that starts with the prefix itself survives the round trip.
        for title in ("A", "Markdown: a guide", "Notes.md"):
            name = drive_mod.file_name(title, "md")
            self.assertEqual(run.title_from_name(name, "text/markdown"), title)
        self.assertEqual(run.title_from_name("A.txt", DOC_MIME), "A.txt")
        self.assertEqual(run.title_from_name("A", "text/plain"), "A")
        self.assertEqual(run.title_from_name("", "text/plain"), "")

    def test_two_created_files_stop_for_review(self):
        for _ in range(2):
            self.drive.add("Interview.txt", txt("Interview", A), props={drive_mod.APP_VIDEO_KEY: A})
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 4)
        self.assertEqual(self.drive.creates, 0)
        self.assertIn("review the folder", self.row()["note"])

    def test_several_files_found_during_an_upload_are_a_per_video_failure(self):
        # The create fails and the recheck finds two files for the video:
        # the note must read as "several files", as the next run's does.
        self.drive.fail_create = 1
        twins = [{"id": "x1"}, {"id": "x2"}]
        with patch.object(drive_mod, "find_uploaded", return_value=twins):
            self.assertEqual(run._run(self.args, self.cfg("txt"), False), 4)
        note = self.row()["note"]
        self.assertIn("review the folder", note)
        self.assertEqual(run.failure_category(note), run.DUPLICATES)

    def test_text_and_markdown_still_upload_once(self):
        for f in ("txt", "md"):
            with self.subTest(f):
                (self.root / "m.json").unlink(missing_ok=True)
                self.drive.store.clear()
                before = self.drive.creates
                run._run(self.args, self.cfg(f), False)
                run._run(self.args, self.cfg(f), False)
                self.assertEqual(self.drive.creates - before, 1)

    def test_failed_save_keeps_the_last_good_manifest_and_stops(self):
        self.videos.append(fetch.Video(B, "Second"))
        self.assertEqual(
            run._run(NS(manifest="m.json", limit=1, apply=True), self.cfg("txt"), False), 0
        )
        good = (self.root / "m.json").read_bytes()
        real_replace = mf.os.replace

        def full_disk(src, dst):
            raise OSError(28, "No space left on device")

        with patch.object(mf.os, "replace", full_disk):
            rc = run._run(self.args, self.cfg("txt"), False)
        self.assertEqual(rc, 5)
        self.assertEqual((self.root / "m.json").read_bytes(), good)
        self.assertNotIn("Manifest saved", self.out.getvalue().split("[APPLY]")[-1])
        self.assertEqual(list(self.root.glob(".*.tmp")), [])
        # The upload that could not be recorded is found, not repeated.
        mf.os.replace = real_replace
        creates = self.drive.creates
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.assertEqual(self.drive.creates, creates)
        self.assertIn(B, json.loads((self.root / "m.json").read_text())["entries"])

    def test_upload_failure_exits_4(self):
        self.drive.fail_create = 5
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 4)

    def test_incomplete_playlist_changes_nothing(self):
        with patch.object(
            run.fetch, "playlist", side_effect=fetch.PlaylistIncomplete("stopped part way")
        ):
            self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_UNUSABLE)
        self.assertFalse((self.root / "m.json").exists())

    def test_rename_uses_each_files_own_format(self):
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.videos[0] = fetch.Video(A, "Interview, renamed")
        # The configured format changed to gdoc; the stored file is still .txt.
        self.assertEqual(run._run(self.args, self.cfg("gdoc"), False), 0)
        f = self.drive.store[self.row()["drive_file_id"]]
        self.assertEqual(f["name"], "Interview, renamed.txt")
        self.assertEqual(self.docs.batches, [])

    def test_rename_updates_the_header_and_rename_to_titles_agrees(self):
        from yt2drive.tools import rename_to_titles

        for file_format, name in (
            ("txt", "Interview (2019).txt"),
            ("md", "Markdown: Interview (2019)"),
        ):
            with self.subTest(file_format):
                self.drive.store.clear()
                (self.root / "m.json").unlink(missing_ok=True)
                self.videos[:] = [fetch.Video(A, "Interview")]
                self.assertEqual(run._run(self.args, self.cfg(file_format), False), 0)
                fid = self.row()["drive_file_id"]
                body = fmt.split_document(self.drive.store[fid]["content"])[1]

                self.videos[:] = [fetch.Video(A, "Interview (2019)")]
                self.assertEqual(run._run(self.args, self.cfg(file_format), False), 0)
                f = self.drive.store[fid]
                fields, new_body = fmt.split_document(f["content"])
                self.assertEqual((f["name"], fields["Title"]), (name, "Interview (2019)"))
                self.assertEqual(new_body, body)
                if file_format == "md":
                    self.assertIn("\n# Interview (2019)\n", f["content"])

                # The header names the new title, so the rename sticks.
                with patch.object(rename_to_titles, "drive_service", return_value=self.drive):
                    self.assertEqual(self.cli(rename_to_titles, "--folder-id", "F", "--apply"), 0)
                self.assertEqual(self.drive.store[fid]["name"], name)
                self.assertEqual(run._run(self.args, self.cfg(file_format), False), 0)
                self.assertEqual(self.drive.store[fid]["name"], name)


class SyncWithMockedDrive(MockedServices):
    """Sync against a mocked Drive."""

    def test_txt_repeat_and_restart(self):
        self.videos.append(fetch.Video(A, "Second listing"))
        self.assertEqual(run._run(self.args, self.cfg, False), 0)
        self.add_file()
        self.assertEqual(run._run(self.args, self.cfg, False), 0)
        self.assertEqual(self.api.create.call_count, 1)
        self.assertEqual(json.loads(self.mc.read_text())["entries"][A]["drive_file_id"], "d1")

    def test_markdown_replay(self):
        self.cfg.file_format = "md"
        self.assertEqual(run._run(self.args, self.cfg, False), 0)
        self.add_file(mime="text/markdown")
        self.assertEqual(run._run(self.args, self.cfg, False), 0)
        self.assertEqual(self.api.create.call_count, 1)
        self.assertEqual(json.loads(self.mc.read_text())["entries"][A]["status"], "completed")

    def test_removed_kept(self):
        self.prepare((A, B))
        self.add_file()
        self.add_file("d2")
        self.assertEqual(run._run(self.args, self.cfg, False), 0)
        self.api.update.assert_not_called()
        self.api.delete.assert_not_called()
        self.assertEqual(json.loads(self.mc.read_text())["entries"][B]["drive_file_id"], "d2")

    def test_docs_replay(self):
        self.cfg.file_format = "gdoc"
        run._run(self.args, self.cfg, False)
        self.add_file(mime=drive.DOC_MIME)
        run._run(self.args, self.cfg, False)
        row = json.loads(self.mc.read_text())["entries"][A]
        self.assertEqual(
            (self.api.create.call_count, row["status"], row["drive_file_id"]),
            (1, "completed", "d1"),
            self.log.getvalue(),
        )
        self.docs.documents().batchUpdate.assert_called()

    def test_style_failure_preserves_file_id(self):
        self.cfg.file_format = "gdoc"
        with patch.object(
            drive, "apply_typography", create=True, side_effect=RuntimeError("style interrupted")
        ):
            run._run(self.args, self.cfg, False)
        row = json.loads(self.mc.read_text())["entries"][A]
        self.assertEqual(row.get("drive_file_id"), "d1")

    def test_failed_upload_signals_problem(self):
        self.api.create.return_value.execute.side_effect = RuntimeError("upload failed")
        rc = run._run(self.args, self.cfg, False)
        self.assertNotEqual(rc, 0, self.log.getvalue())

    def test_ctrl_c_exits_130_in_one_line_and_releases_the_lock(self):
        from yt2drive.pipeline import lock

        self.videos.append(fetch.Video(B, "Second"))
        captions = [VTT, KeyboardInterrupt()]
        with (
            patch.object(run, "load_config", return_value=self.cfg),
            patch.object(fetch, "captions", side_effect=captions),
            patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            rc = self.cli(run, "--apply", "--manifest", self.mc)
        self.assertEqual(rc, 130)
        self.assertEqual(
            err.getvalue().strip(),
            "yt2drive sync: interrupted (Ctrl-C). "
            "Finished videos are recorded; the next run resumes from here.",
        )
        # The lock is gone and the first video, finished before Ctrl-C, is saved.
        self.assertFalse(lock._lock_path("F").exists())
        with lock.FolderLock("F"):
            pass
        rows = json.loads(self.mc.read_text())["entries"]
        self.assertEqual({vid: r["status"] for vid, r in rows.items()}, {A: "completed"})
        self.assertEqual([p.name for p in self.root.glob(".*.tmp")], [])

    def test_a_manifest_another_folder_is_saving_is_refused(self):
        from yt2drive.pipeline import lock

        with (
            patch.object(run, "load_config", return_value=self.cfg),
            lock.ManifestLock(self.mc, "OTHERFOLDER01", "other.json"),
        ):
            rc = self.cli(run, "--apply", "--manifest", self.mc)
        self.assertEqual(rc, run.EXIT_LOCKED)
        self.assertIn("is already in use", self.log.getvalue())
        self.assertFalse(self.mc.exists())
        self.api.create.assert_not_called()

    def test_save_error_is_not_success(self):
        full = OSError(errno.ENOSPC, "mock disk full")
        with patch.object(mf.os, "fsync", side_effect=full):
            try:
                rc = run._run(self.args, self.cfg, False)
            except OSError:
                return
        self.assertNotEqual(rc, 0, self.log.getvalue())
        self.assertNotIn("Manifest saved", self.log.getvalue())


class FailurePaths(SyncFixture):
    """Exit codes for each way a run can fail, and the loop's recovery paths."""

    def cfg_expecting(self, email):
        return config.Config("p", "", "F", "txt", "home", False, True, 60, email)

    def test_a_missing_folder_is_this_jobs_problem(self):
        self.drive.faults = {"get": [FakeHttpError(404, "File not found: F")]}
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_UNUSABLE)
        self.assertIn("could not read the Drive folder", self.out.getvalue())
        self.assertEqual(self.drive.creates, 0)

    def test_a_read_only_folder_is_this_jobs_problem(self):
        real = fakes._Files._meta

        def read_only(files, fid):
            meta = real(files, fid)
            meta.get("capabilities", {})["canAddChildren"] = False
            return meta

        with patch.object(fakes._Files, "_meta", read_only):
            self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_UNUSABLE)
        self.assertIn("cannot add files", self.out.getvalue())
        self.assertEqual(self.drive.creates, 0)

    def test_a_deleted_or_private_playlist_is_this_jobs_problem(self):
        with patch.object(run.fetch, "playlist", side_effect=fetch.Unavailable("does not exist")):
            self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_UNUSABLE)
        self.assertFalse((self.root / "m.json").exists())

    def test_a_manifest_that_cannot_be_used_is_this_jobs_problem(self):
        # Exit 6, so a queue goes on to its next job; nothing is written.
        cases = {
            "corrupt": '{"folder_id": "F", "entr',
            "another folder": '{"folder_id": "OTHER", "entries": {}}',
        }
        for label, text in cases.items():
            with self.subTest(label):
                (self.root / "m.json").write_text(text, encoding="utf-8")
                self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_UNUSABLE)
                self.assertEqual(self.drive.creates, 0)
                self.assertEqual((self.root / "m.json").read_text(encoding="utf-8"), text)
        self.assertIn("m.json is unreadable", self.out.getvalue())
        self.assertIn("(from config.toml)", self.out.getvalue())

    def test_a_queue_jobs_folder_mismatch_names_jobs_toml(self):
        (self.root / "m.json").write_text('{"folder_id": "OTHER", "entries": {}}')
        args = NS(manifest="m.json", limit=0, apply=True, folder_id="F")
        self.assertEqual(run._run(args, self.cfg("txt"), False), run.EXIT_UNUSABLE)
        self.assertIn(
            "this run writes to folder : F (from jobs.toml or --folder-id)", self.out.getvalue()
        )
        self.assertNotIn("config.toml", self.out.getvalue())

    def test_the_wrong_account_cannot_start(self):
        rc = run._run(self.args, self.cfg_expecting("someone@example.com"), False)
        self.assertEqual(rc, run.EXIT_START)
        self.assertIn(
            "REFUSING: profile 'home' is signed in as tester@example.com", self.out.getvalue()
        )
        self.assertEqual(run._run(self.args, self.cfg_expecting("tester@example.com"), False), 0)

    def test_an_account_that_cannot_be_checked_cannot_start(self):
        unauthorised = FakeHttpError(401, "Invalid Credentials")
        with patch.object(run.auth, "signed_in_email", side_effect=unauthorised):
            rc = run._run(self.args, self.cfg_expecting("tester@example.com"), False)
        self.assertEqual(rc, run.EXIT_START)

    def test_a_bug_while_listing_the_folder_is_not_reported_as_a_drive_failure(self):
        with (
            patch.object(run, "reconcile", side_effect=NameError("name '_Req' is not defined")),
            self.assertRaises(NameError),
        ):
            run._run(self.args, self.cfg("txt"), False)
        self.assertNotIn("could not list the Drive folder", self.out.getvalue())

    def test_a_temporary_drive_failure_at_the_start_stops_the_run(self):
        # Retried, then exit 2 ("try again later"), not 1 ("configuration").
        cases = {
            "network on the folder read": {"get": [ConnectionResetError("reset")] * 5},
            "timeout on the folder read": {"get": [TimeoutError("timed out")] * 5},
            "rate limit on the folder read": {
                "get": [FakeHttpError(403, "slow down", "userRateLimitExceeded")] * 5
            },
            "429 on the folder read": {"get": [FakeHttpError(429, "too many")] * 5},
            "daily quota on the folder read": {
                "get": [FakeHttpError(403, "daily limit", "dailyLimitExceeded")] * 5
            },
            "quota on the folder listing": {
                "list": [FakeHttpError(403, "quota", "quotaExceeded")] * 5
            },
            "503 on the folder listing": {"list": [FakeHttpError(503, "backend")] * 5},
            "500 on the folder listing": {"list": [FakeHttpError(500, "backend")] * 5},
            "network on the folder listing": {"list": [ConnectionResetError("reset")] * 5},
            # A plain OSError, as the Google client passes it on.
            "unreachable network on the folder read": {
                "get": [OSError(errno.ENETUNREACH, "Network is unreachable")] * 5
            },
            "no route on the folder read": {
                "get": [OSError(errno.EHOSTUNREACH, "No route to host")] * 5
            },
            "unreachable network on the folder listing": {
                "list": [OSError(errno.ENETUNREACH, "Network is unreachable")] * 5
            },
        }
        for label, faults in cases.items():
            with self.subTest(label):
                self.drive.faults = {k: list(v) for k, v in faults.items()}
                self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_STOPPED)
                self.assertIn("This looks temporary", self.out.getvalue())
                self.assertEqual(self.drive.creates, 0)
                self.assertFalse((self.root / "m.json").exists())

    def test_a_permanent_drive_failure_at_the_start_is_still_a_setup_problem(self):
        for where in ("get", "list"):
            with self.subTest(where):
                self.drive.faults = {where: [FakeHttpError(403, "insufficientPermissions")]}
                self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_START)
                self.assertEqual(self.drive.creates, 0)

    def test_a_temporary_failure_checking_the_account_stops_the_run(self):
        for exc in (
            run.QuotaExhausted("quota"),
            FakeHttpError(503, "backend"),
            ConnectionRefusedError(),
        ):
            with self.subTest(exc=exc):
                with patch.object(run.auth, "signed_in_email", side_effect=exc):
                    rc = run._run(self.args, self.cfg_expecting("tester@example.com"), False)
                self.assertEqual(rc, run.EXIT_STOPPED)

    def test_a_file_deleted_in_drive_is_uploaded_again(self):
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        first = self.row()["drive_file_id"]
        self.drive.store[first]["trashed"] = True
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.assertIn("no longer in Drive", self.out.getvalue())
        self.assertEqual(self.drive.creates, 2)
        self.assertNotEqual(self.row()["drive_file_id"], first)
        self.assertEqual(self.row()["status"], mf.COMPLETED)

    def test_more_than_ten_missing_files_are_summarised(self):
        ids = [f"{n:011d}" for n in range(12)]
        m = mf.Manifest(self.root / "m.json", "F")
        for vid in ids:
            m.record(mf.Entry(vid, mf.COMPLETED, "Gone", "gone-" + vid))
        m.save()
        self.videos[:] = [fetch.Video(vid, "Gone") for vid in ids]
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.assertIn("12 manifest entries point at documents", self.out.getvalue())
        self.assertIn("... and 2 more", self.out.getvalue())
        self.assertEqual(self.drive.creates, 12)

    def test_throttled_captions_back_off_then_succeed(self):
        with (
            patch.object(
                run.fetch,
                "captions",
                side_effect=[fetch.RateLimited("429"), fetch.RateLimited("429"), VTT],
            ) as captions,
            patch.object(run.time, "sleep") as sleep,
        ):
            self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.assertEqual(captions.call_count, 3)
        delays = [c.args[0] for c in sleep.call_args_list]
        self.assertEqual(len(delays), 2)
        self.assertGreaterEqual(delays[0], run.CAPTION_BASE_DELAY)
        self.assertGreaterEqual(delays[1], 2 * run.CAPTION_BASE_DELAY)
        self.assertIn("throttled by YouTube", self.out.getvalue())
        self.assertIn("pacing: 2.2x slower (2 throttles this run)", self.out.getvalue())

    def test_a_sustained_throttle_trips_the_breaker_and_stops_early(self):
        self.videos[:] = [fetch.Video(f"{n:011d}", f"Video {n}") for n in range(7)]
        with patch.object(run.fetch, "captions", side_effect=fetch.RateLimited("429")) as captions:
            result = run.sync(self.args, self.cfg("txt"), False)
        self.assertEqual(result.exit_code, run.EXIT_STOPPED)
        self.assertEqual(captions.call_count, 5 * run.CAPTION_ATTEMPTS)
        self.assertEqual(len(result.failed), 5)
        self.assertIn("RUN STOPPED EARLY", self.out.getvalue())
        self.assertIn("Reached 5 of 7.", self.out.getvalue())
        rows = json.loads((self.root / "m.json").read_text())["entries"]
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(r["status"] == mf.FAILED for r in rows.values()))
        self.assertEqual(self.drive.creates, 0)

    def test_exhausted_quota_stops_before_the_next_video(self):
        self.videos.append(fetch.Video(B, "Second"))
        with patch.object(
            run.drive_mod, "upload_document", side_effect=run.QuotaExhausted("quota")
        ) as upload:
            result = run.sync(self.args, self.cfg("txt"), False)
        self.assertEqual(result.exit_code, run.EXIT_STOPPED)
        self.assertEqual(upload.call_count, 1)
        self.assertIn("STOPPING: quota", self.out.getvalue())
        self.assertIn("Reached 0 of 2.", self.out.getvalue())

    def test_a_rate_limit_that_outlasts_the_upload_retries_stops_the_run(self):
        self.videos.append(fetch.Video(B, "Second"))
        limited = FakeHttpError(403, "User rate limit exceeded", "userRateLimitExceeded")
        self.drive.faults = {"create": [limited] * drive_mod.CREATE_ATTEMPTS}
        result = run.sync(self.args, self.cfg("txt"), False)
        self.assertEqual(result.exit_code, run.EXIT_STOPPED)
        self.assertIn("STOPPING: rate limited after 3 upload attempts", self.out.getvalue())
        self.assertIn("Reached 0 of 2.", self.out.getvalue())
        self.assertEqual(self.drive.creates, 0)
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_OK)
        self.assertEqual(self.drive.creates, 2)

    def test_a_failed_checkpoint_save_stops_the_run(self):
        with patch.object(mf.Manifest, "save", side_effect=mf.ManifestSaveError("disk full")):
            result = run.sync(self.args, self.cfg("gdoc"), False)
        self.assertEqual(result.exit_code, run.EXIT_UNSAVED)
        self.assertIn("MANIFEST NOT SAVED", self.out.getvalue())
        self.assertEqual(self.drive.creates, 1)

    def test_a_failed_rename_is_retried_next_run(self):
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.videos[0] = fetch.Video(A, "Interview, renamed")
        with patch.object(run.drive_mod, "rename", side_effect=RuntimeError("500")):
            result = run.sync(self.args, self.cfg("txt"), False)
        self.assertEqual((result.exit_code, result.rename_failures), (run.EXIT_PARTIAL, [A]))
        self.assertIn("Renamed     : 0 (1 failed)", self.out.getvalue())
        self.assertEqual(self.row()["title"], "Interview")
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.assertEqual(self.row()["title"], "Interview, renamed")

    def test_exhausted_quota_during_renames_stops_the_run(self):
        ids = [A, B, "c1234567890"]
        self.videos[:] = [fetch.Video(vid, f"Video {n}") for n, vid in enumerate(ids)]
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.videos[:] = [fetch.Video(vid, f"Renamed {n}") for n, vid in enumerate(ids)]
        with patch.object(
            run.drive_mod, "rename", side_effect=run.QuotaExhausted("rate limited")
        ) as rename:
            result = run.sync(self.args, self.cfg("txt"), False)
        # One rename meets the quota; the others are not tried.
        self.assertEqual(rename.call_count, 1)
        self.assertEqual(result.exit_code, run.EXIT_STOPPED)
        self.assertEqual(result.rename_failures, [])
        self.assertIn("STOPPING renames: rate limited", self.out.getvalue())
        self.assertIn("RUN STOPPED EARLY", self.out.getvalue())
        # The manifest is saved and keeps the old titles, so the next run renames.
        self.assertEqual(self.row(A)["title"], "Video 0")
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.assertEqual(self.row(A)["title"], "Renamed 0")

    def test_exhausted_rate_limit_from_drive_during_renames_stops_the_run(self):
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.videos[0] = fetch.Video(A, "Interview, renamed")
        calls = []

        def limited():
            calls.append(1)
            raise FakeHttpError(403, "slow down", "userRateLimitExceeded")

        # Through the real retry code: retried, then QuotaExhausted.
        with patch.object(
            run.drive_mod, "download_text", side_effect=lambda *a: drive_mod.with_retry(limited)
        ):
            result = run.sync(self.args, self.cfg("txt"), False)
        self.assertEqual(result.exit_code, run.EXIT_STOPPED)
        self.assertEqual(len(calls), resilience.MAX_ATTEMPTS)

    def test_a_placeholder_title_never_renames_a_file(self):
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        for title in ("[Private video]", "[Deleted video]", "[Unavailable video]"):
            self.videos[0] = fetch.Video(A, title)
            self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
            self.assertEqual(self.drive.store[self.row()["drive_file_id"]]["name"], "Interview.txt")

    def test_a_video_without_a_title_waits_for_one(self):
        self.videos[0] = fetch.Video(A, "[Unavailable video]")
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_PARTIAL)
        self.assertEqual(self.drive.store, {})
        self.assertEqual(self.row()["status"], mf.FAILED)
        self.assertEqual(run.failure_category(self.row()["note"]), run.VIDEO_ERROR)
        self.videos[0] = fetch.Video(A, "Interview")
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.assertEqual(self.drive.store[self.row()["drive_file_id"]]["name"], "Interview.txt")


class Limit(SyncFixture):
    """--limit reaches new videos even behind ones that have nothing to fetch."""

    D1, D2 = "d1234567890", "e1234567890"

    def setUp(self):
        super().setUp()
        m = mf.Manifest(self.root / "m.json", "F")
        m.record(mf.Entry(self.D1, mf.NO_CAPTIONS, "No captions"))
        m.record(mf.Entry(self.D2, mf.UNAVAILABLE, "[Private video]"))
        m.save()
        self.videos[:] = [
            fetch.Video(self.D1, "No captions"),
            fetch.Video(self.D2, "[Private video]"),
            fetch.Video(A, "Interview"),
        ]
        self.fetched = []

        def captions(video_id, cookies):
            self.fetched.append(video_id)
            if video_id == self.D1:
                raise fetch.NoCaptions("none")
            if video_id == self.D2:
                raise fetch.Unavailable("private video")
            return VTT

        self.enterContext(patch.object(run.fetch, "captions", side_effect=captions))

    def limited(self, n):
        return run.sync(NS(manifest="m.json", limit=n, apply=True), self.cfg("txt"), False)

    def test_new_videos_come_before_known_empty_ones(self):
        for _ in range(3):
            self.limited(2)
        self.assertEqual(self.fetched[:2], [A, self.D1])
        self.assertEqual(len(self.drive.live()), 1)
        self.assertEqual(self.row()["status"], mf.COMPLETED)

    def test_known_empty_videos_are_still_retried_within_the_limit(self):
        self.limited(3)
        self.assertEqual(self.fetched, [A, self.D1, self.D2])

    def test_failed_videos_come_after_new_ones(self):
        m = mf.Manifest.load_or_new("F", "m.json")
        m.record(mf.Entry(self.D2, mf.FAILED, "Was throttled"))
        m.save()
        self.limited(2)
        self.assertEqual(self.fetched, [A, self.D2])

    def test_videos_that_always_fail_do_not_starve_new_ones(self):
        X, Y = "x1234567890", "y1234567890"
        self.videos[:] = [
            fetch.Video(X, "Always fails"),
            fetch.Video(self.D1, "No captions"),
            fetch.Video(Y, "Always fails too"),
            fetch.Video(A, "Interview"),
        ]
        real = run.fetch.captions.side_effect

        def captions(video_id, cookies):
            if video_id in (X, Y):
                self.fetched.append(video_id)
                raise fetch.FetchFailed("Some unrecognised extractor error")
            return real(video_id, cookies)

        with patch.object(run.fetch, "captions", side_effect=captions):
            self.assertEqual(self.limited(2).exit_code, run.EXIT_PARTIAL)  # X and Y, new
            self.assertEqual(self.fetched, [X, Y])
            self.assertEqual(self.limited(1).exit_code, run.EXIT_OK)  # A, new
            self.assertEqual(self.fetched[2:], [A])
            self.assertEqual(self.row(A)["status"], mf.COMPLETED)
            self.limited(3)  # the failed ones, then the known empty one
            self.assertEqual(self.fetched[3:], [X, Y, self.D1])

    def test_without_a_limit_new_videos_still_come_first(self):
        self.limited(0)
        self.assertEqual(self.fetched, [A, self.D1, self.D2])


class PagedListing(SyncFixture):
    """A folder listed over several pages is read in full."""

    def test_every_page_of_the_folder_is_read(self):
        ids = [f"p{n:010d}" for n in range(7)]
        self.videos[:] = [fetch.Video(v, f"Video {n}") for n, v in enumerate(ids)]
        self.drive.max_page_size = 2
        self.drive.add("notes.pdf", "not a transcript", mime="application/pdf")
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_OK)
        self.assertEqual(self.drive.creates, 7)

        # A file on the last page is trashed: only it is uploaded again.
        last = drive_mod.list_docs(self.drive, "F")[-1]
        self.drive.store[last["id"]]["trashed"] = True
        calls = self.drive.list_calls
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), run.EXIT_OK)
        self.assertEqual(self.drive.creates, 8)
        self.assertGreaterEqual(self.drive.list_calls - calls, 3)  # 6 live files, 2 a page

    def test_list_docs_keeps_only_transcript_types(self):
        self.drive.max_page_size = 1
        for n, mime in enumerate(["text/plain", "application/pdf", DOC_MIME, "text/markdown"]):
            self.drive.add(f"file {n}", "x", mime=mime)
        names = [f["name"] for f in drive_mod.list_docs(self.drive, "F")]
        self.assertEqual(names, ["file 0", "file 2", "file 3"])


class RepeatFailures(SyncFixture):
    """Videos that fail on every run never stop the run before new ones."""

    STUCK = [f"s{n:010d}" for n in range(6)]
    PREMIERE = "ERROR: [youtube] xyz: Premieres in 3 days"

    def setUp(self):
        super().setUp()
        self.fetched: list[str] = []
        self.failing = self.premiere

        def captions(video_id, cookies):
            self.fetched.append(video_id)
            if video_id in self.STUCK:
                raise self.failing()
            return VTT

        self.enterContext(patch.object(run.fetch, "captions", side_effect=captions))
        self.videos[:] = [fetch.Video(v, f"Stuck {v}") for v in self.STUCK]

    def premiere(self):
        return fetch.FetchFailed(self.PREMIERE)

    def run_once(self):
        return run.sync(self.args, self.cfg("txt"), False)

    def test_a_new_video_behind_repeat_failures_is_processed(self):
        # The first run fails all six: the breaker stops it after five,
        # each about its own video, so it exits 4, not 2.
        first = self.run_once()
        self.assertEqual((first.exit_code, len(first.failed)), (run.EXIT_PARTIAL, 5))
        self.assertTrue(first.per_video_stop)
        self.videos.append(fetch.Video(A, "New upload"))
        self.fetched.clear()
        second = self.run_once()
        # New first: the sixth, never reached before, then the new upload.
        self.assertEqual(self.fetched[:2], [self.STUCK[5], A])
        self.assertEqual(self.row(A)["status"], mf.COMPLETED)
        # The five fail as before and are not counted; the sixth is new.
        self.assertEqual((second.exit_code, len(second.failed)), (run.EXIT_PARTIAL, 6))
        self.assertIn("the same as last run", self.out.getvalue())
        self.assertEqual(self.run_once().exit_code, run.EXIT_PARTIAL)

    def test_a_different_failure_still_counts(self):
        self.run_once()
        self.failing = lambda: fetch.FetchFailed("ERROR: Unable to download webpage")
        result = self.run_once()
        self.assertEqual((len(result.failed), result.reached), (5, 5))
        self.assertTrue(result.stopped_early)

    def test_throttling_now_still_trips_the_breaker_on_retries(self):
        self.failing = lambda: fetch.RateLimited("HTTP Error 429")
        self.assertEqual(self.run_once().exit_code, run.EXIT_STOPPED)
        result = self.run_once()  # the same throttle message as last run
        self.assertEqual((result.exit_code, len(result.failed)), (run.EXIT_STOPPED, 5))

    def test_new_videos_failing_now_trip_the_breaker_first(self):
        self.run_once()
        fresh = [f"n{n:010d}" for n in range(5)]
        self.videos += [fetch.Video(v, "New") for v in fresh]
        self.STUCK = self.STUCK + fresh
        self.fetched.clear()
        result = self.run_once()
        self.assertEqual(result.exit_code, run.EXIT_PARTIAL)
        self.assertTrue(result.stopped_early)
        self.assertEqual(self.fetched, [self.STUCK[5], *fresh[:4]])

    def renamed_with_stuck_videos(self):
        """A synced video A renamed on YouTube, behind the stuck videos."""
        self.videos[:] = [fetch.Video(A, "Interview")]
        self.assertEqual(self.run_once().exit_code, run.EXIT_OK)
        self.videos[:] = [fetch.Video(A, "Interview, renamed")] + [
            fetch.Video(v, "Stuck") for v in self.STUCK
        ]

    def test_no_renames_once_the_run_has_stopped_for_a_systemic_reason(self):
        self.renamed_with_stuck_videos()
        self.failing = lambda: fetch.RateLimited("HTTP Error 429")
        with patch.object(run.drive_mod, "rename") as rename:
            result = self.run_once()
        self.assertEqual(result.exit_code, run.EXIT_STOPPED)
        rename.assert_not_called()
        self.assertEqual(self.row(A)["title"], "Interview")

    def test_renames_still_run_when_only_per_video_failures_stopped_the_run(self):
        self.renamed_with_stuck_videos()
        result = self.run_once()  # five new premieres trip the breaker
        self.assertEqual(result.exit_code, run.EXIT_PARTIAL)
        self.assertTrue(result.per_video_stop)
        self.assertEqual(result.renamed, [("Interview", "Interview, renamed")])
        self.assertEqual(self.row(A)["title"], "Interview, renamed")
        self.assertEqual(
            self.drive.store[self.row(A)["drive_file_id"]]["name"], "Interview, renamed.txt"
        )

    def test_quota_during_renames_after_a_per_video_stop_exits_2(self):
        # The renames that follow a per-video stop meet exhausted quota:
        # that is systemic, so the run exits 2 under the usual banner.
        self.renamed_with_stuck_videos()
        quota = run.QuotaExhausted("rate limited after 5 attempts")
        with patch.object(run.drive_mod, "rename", side_effect=quota) as rename:
            result = self.run_once()
        rename.assert_called_once()
        self.assertEqual(result.exit_code, run.EXIT_STOPPED)
        self.assertFalse(result.per_video_stop)
        self.assertEqual(result.stopped_early, "rate limited after 5 attempts")
        out = self.out.getvalue()
        self.assertIn("RUN STOPPED EARLY", out)
        self.assertNotIn("PER-VIDEO", out)
        self.assertEqual(self.row(A)["title"], "Interview")

    def test_a_premiere_countdown_is_the_same_failure_on_every_run(self):
        # yt-dlp's message changes between runs; the category does not.
        days = iter(range(99, 0, -1))
        self.failing = lambda: fetch.FetchFailed(
            f"ERROR: [youtube] xyz: Premieres in {next(days)} days"
        )
        self.assertEqual(self.run_once().exit_code, run.EXIT_PARTIAL)
        self.videos.append(fetch.Video(A, "New upload"))
        self.assertEqual(self.run_once().exit_code, run.EXIT_PARTIAL)
        self.assertEqual(self.row(A)["status"], mf.COMPLETED)
        self.assertEqual(self.run_once().exit_code, run.EXIT_PARTIAL)

    def test_an_unknown_yt_dlp_error_repeated_is_not_counted(self):
        self.failing = lambda: fetch.FetchFailed(
            "ERROR: [youtube] xyz: Some new extractor message 4f1c"
        )
        self.run_once()
        self.failing = lambda: fetch.FetchFailed(
            "ERROR: [youtube] xyz: Some new extractor message 9a2b"
        )
        self.assertEqual(self.run_once().exit_code, run.EXIT_PARTIAL)

    def test_a_network_failure_counts_even_on_a_repeat(self):
        self.failing = lambda: fetch.FetchFailed("yt-dlp timed out after 300s")
        self.assertEqual(self.run_once().exit_code, run.EXIT_STOPPED)
        result = self.run_once()
        self.assertEqual((result.exit_code, len(result.failed)), (run.EXIT_STOPPED, 5))
        self.assertFalse(result.per_video_stop)

    def test_a_drive_error_counts_even_on_a_repeat(self):
        self.failing = None
        self.STUCK = []
        self.videos[:] = [fetch.Video(f"u{n:010d}", f"Talk {n}") for n in range(8)]
        for _ in range(3):
            self.drive.faults["create"] = [
                FakeHttpError(403, "Insufficient permissions", "insufficientPermissions")
                for _ in range(100)
            ]
            result = self.run_once()
            self.assertEqual((result.exit_code, len(result.failed)), (run.EXIT_STOPPED, 5))
            self.assertFalse(result.per_video_stop)

    def test_a_full_drive_stops_every_run_at_the_first_upload(self):
        self.STUCK = []
        self.videos[:] = [fetch.Video(f"u{n:010d}", f"Talk {n}") for n in range(40)]
        for _ in range(3):
            self.drive.faults["create"] = [
                FakeHttpError(
                    403, "The user's Drive storage quota has been exceeded.", "storageQuotaExceeded"
                )
                for _ in range(100)
            ]
            result = self.run_once()
            self.assertEqual(result.exit_code, run.EXIT_STOPPED)
            self.assertIn("storage is full", result.stopped_early)
            self.assertEqual(100 - len(self.drive.faults["create"]), 1)
            self.assertEqual(result.failed, [])
        self.assertEqual(self.drive.creates, 0)

    def test_failure_categories(self):
        cases = {
            "rate limited: YouTube is throttling caption requests": run.THROTTLED,
            "caption fetch failed: yt-dlp timed out after 300s": run.NETWORK,
            "caption fetch failed: ERROR: unable to download: HTTP Error 503: Service Unavailable": run.NETWORK,
            "caption fetch failed: ERROR: [youtube] x: Premieres in 2 days": run.PREMIERE,
            "caption fetch failed: ERROR: [youtube] x: This live event will begin in 5 hours.": run.PREMIERE,
            "caption fetch failed: ERROR: [youtube] x: Unknown extractor error": run.VIDEO_ERROR,
            "2 files already created for this video; review the folder": run.DUPLICATES,
            "<HttpError 403 ... storageQuotaExceeded>": run.DRIVE,
            "document missing from Drive; queued for reprocessing": run.DRIVE,
            "": run.DRIVE,
        }
        for note, category in cases.items():
            with self.subTest(note=note):
                self.assertEqual(run.failure_category(note), category)


class SharedDrives(SyncFixture):
    """Every Drive call works in a shared drive, not only in My Drive."""

    def setUp(self):
        super().setUp()
        self.calls = []
        real = self.drive.files

        class Recording:
            def __getattr__(inner, method):
                def call(*args, **kwargs):
                    self.calls.append((method, kwargs))
                    return getattr(real(), method)(*args, **kwargs)

                return call

        self.drive.files = Recording

    def test_every_call_names_all_drives(self):
        from yt2drive.tools import bootstrap, rename_to_titles

        for file_format in ("txt", "gdoc"):
            self.drive.store.clear()
            (self.root / "m.json").unlink(missing_ok=True)
            self.videos[:] = [fetch.Video(A, "Interview")]
            self.drive.add("Old.txt", txt("Old", B), props={drive_mod.APP_VIDEO_KEY: B})
            self.videos.append(fetch.Video(B, "Old"))
            self.assertEqual(run._run(self.args, self.cfg(file_format), False), 0)
            self.drive.store[self.row()["drive_file_id"]]["trashed"] = True
            self.videos[:] = [fetch.Video(A, "Renamed"), fetch.Video(B, "Old, renamed")]
            with patch.object(run.drive_mod, "update_title_line", return_value=True):
                self.assertEqual(run._run(self.args, self.cfg(file_format), False), 0)
        with patch.object(rename_to_titles, "drive_service", return_value=self.drive):
            self.assertEqual(self.cli(rename_to_titles, "--folder-id", "F", "--apply"), 0)
        cfg = NS(folder_id="F", playlist_url="p", cookies_from_browser="")
        with (
            patch.object(bootstrap, "drive_service", return_value=self.drive),
            patch.object(bootstrap.config_mod, "load", return_value=cfg),
            patch.object(bootstrap, "playlist_titles", return_value={}),
        ):
            self.assertEqual(self.cli(bootstrap, "--manifest", "b.json"), 0)
        methods = {m for m, _ in self.calls}
        self.assertTrue({"get", "get_media", "list", "create", "update", "export"} <= methods)
        for method, kwargs in self.calls:
            if method == "export":  # files.export has no such parameter
                continue
            self.assertIs(kwargs.get("supportsAllDrives"), True, (method, kwargs))
            if method == "list":
                self.assertIs(kwargs.get("includeItemsFromAllDrives"), True, kwargs)
