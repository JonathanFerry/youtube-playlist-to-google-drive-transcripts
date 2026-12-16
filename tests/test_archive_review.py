"""Synthetic regression tests. Run with python -m unittest tests.test_archive_review -v."""

import io
import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from threading import Barrier, BrokenBarrierError
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

import run
import run_queue
from pipeline import auth, clean, config, drive, fetch, lock, manifest
from pipeline import format as fmt
from tools import audit, bootstrap, dedupe, dedupe_all, export, normalize_typography

A, B = "a1234567890", "b1234567890"
VTT = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nOne small step.\n"
CFG = (
    '[auth]\naccount = "home"\n[source]\nplaylist_url = "https://www.youtube.com/playlist?list=PLsample"\n'
    '[destination]\nfolder_id = "FOLDER0000"\n[behaviour]\n'
)


class ArchiveReview(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.enterContext(redirect_stdout(io.StringIO()))
        self.drive = MagicMock()
        self.api = self.drive.files.return_value
        self.api.get.return_value.execute.return_value = {"name": "Demo", "mimeType": "text/plain"}
        self.api.create.return_value.execute.side_effect = [{"id": "d1"}, {"id": "d2"}]
        self.docs = MagicMock()
        self.docs.documents().get().execute.return_value = {
            "body": {"content": [{"endIndex": 19, "paragraph": {}}]}
        }
        self.cfg = config.Config("playlist", "", "F", "txt", "home", False, True, 60)
        self.mc = self.root / "manifest.json"
        self.cfgfile = self.root / "config.toml"
        self.cfgfile.write_text(CFG, encoding="utf-8")
        self.args = NS(manifest=str(self.mc), limit=0, apply=True)
        self.videos = [fetch.Video(A, "Interview")]
        self.files = []
        for mod in (run, bootstrap, dedupe, export, normalize_typography):
            self.enterContext(patch.object(mod, "drive_service", return_value=self.drive))
            if hasattr(mod, "docs_service"):
                self.enterContext(patch.object(mod, "docs_service", return_value=self.docs))
        for mod, names in (
            (run_queue, ("CONFIG_DIR", "STATE_DIR")),
            (audit, ("CONFIG_DIR", "STATE_DIR")),
            (dedupe, ("STATE_DIR",)),
            (export, ("STATE_DIR",)),
        ):
            for name in names:
                self.enterContext(patch.object(mod, name, self.root))
        self.enterContext(patch.object(lock, "LOCK_DIR", self.root / ".locks"))
        for mod in (manifest, auth):
            self.enterContext(patch.object(mod, "BASE_DIR", self.root))
        self.enterContext(
            patch.object(auth, "get_credentials", side_effect=AssertionError("offline"))
        )
        self.enterContext(patch.object(run.time, "sleep"))
        self.enterContext(patch.object(drive, "list_docs", return_value=self.files))
        self.enterContext(patch.object(fetch, "playlist", return_value=self.videos))
        self.enterContext(patch.object(fetch, "captions", return_value=VTT))

    def cli(self, mod, *args):
        with patch.object(sys, "argv", [mod.__name__, *map(str, args)]):
            try:
                return mod.main()
            except SystemExit as error:
                return error.code

    def prepare(self, ids=(A,), folder="F"):
        m = manifest.Manifest(self.mc, folder)
        for i, vid in enumerate(ids, 1):
            m.record(manifest.Entry(vid, manifest.COMPLETED, "Interview", f"d{i}"))
        m.save()

    def add_file(self, fid="d1", mime="text/plain"):
        self.files.append({"id": fid, "name": "Interview.txt", "mimeType": mime})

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

    def test_save_error_is_not_success(self):
        with patch.object(Path, "write_text", side_effect=OSError("mock disk full")):
            try:
                rc = run._run(self.args, self.cfg, False)
            except OSError:
                return
        self.assertNotEqual(rc, 0, self.log.getvalue())
        self.assertNotIn("Manifest saved", self.log.getvalue())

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

    def test_unrelated_link_is_not_a_transcript(self):
        self.add_file()
        with (
            patch.object(config, "load", return_value=self.cfg),
            patch.object(bootstrap, "list_docs", return_value=self.files),
            patch.object(bootstrap, "playlist_titles", return_value={}),
            patch.object(bootstrap, "read_header", return_value=f"Notes\nSee https://youtu.be/{A}"),
        ):
            self.cli(bootstrap, "--manifest", self.mc, "--apply")
        if self.mc.exists():
            self.assertNotIn(A, json.loads(self.mc.read_text())["entries"])

    def test_two_simultaneous_writers(self):
        # Pause each contender just after checking an absent lock file.
        # No real PID checks, process signals or live files.
        initial, arrived = Barrier(2), Barrier(2)
        original = Path.exists
        target = lock.LOCK_DIR / "F.lock"
        winners = []

        def exists(path):
            answer = original(path)
            if path == target and not answer:
                try:
                    initial.wait(timeout=2)
                except BrokenBarrierError:
                    pass
            return answer

        def attempt(label):
            try:
                with lock.FolderLock("F", label):
                    winners.append(label)
                    arrived.wait(timeout=3)
            except lock.AlreadyRunning:
                arrived.abort()
            except BrokenBarrierError:
                pass

        with (
            patch.object(lock, "_pid_alive", return_value=True),
            patch.object(Path, "exists", exists),
            ThreadPoolExecutor(2) as pool,
        ):
            list(pool.map(attempt, ("one", "two")))
        self.assertEqual(len(winners), 1, winners)

    def test_job_settings_stay_local(self):
        job = {"name": "A", "account": "work", "playlist_url": "one", "folder_id": "F1"}
        with patch.object(run_queue.subprocess, "run", return_value=NS(returncode=0)):
            run_queue.run_job(job, 1, 1)
        self.assertEqual(self.cfgfile.read_text(), CFG)

    def test_queue_profile_does_not_carry_over(self):
        seen = []

        def child(cmd, *args, **kwargs):
            # Settings now travel on the child's command line; config.toml
            # is never rewritten (adapted from the review's original mock,
            # which read the shared file).
            seen.append(cmd[cmd.index("--account") + 1])
            return NS(returncode=0)

        with patch.object(run_queue.subprocess, "run", side_effect=child):
            run_queue.run_job(
                dict(name="A", account="work", playlist_url="one", folder_id="F1"), 1, 2
            )
            run_queue.run_job(dict(name="B", playlist_url="two", folder_id="F2"), 2, 2)
        self.assertEqual(seen, ["work", "home"])

    def test_bad_profile_config_stops(self):
        self.cfgfile.write_text("[auth\n", encoding="utf-8")
        with self.assertRaises((ValueError, SystemExit)):
            auth._profile_from_config()

    def test_quoted_false_is_rejected(self):
        self.cfgfile.write_text(CFG + 'sync_renames = "false"\n', encoding="utf-8")
        with self.assertRaises((ValueError, SystemExit, TypeError)):
            config.load(self.cfgfile)

    def test_report_includes_default_manifest(self):
        self.prepare()
        _, tables, _ = audit.build()
        self.assertEqual([(n, good) for _, n, good, _ in tables], [(1, 1)])

    def test_partial_playlist_is_incomplete(self):
        proc = NS(stdout=f"{A}\tTitle\n", returncode=1, stderr="playlist page failed")
        # setUp normally replaces playlist. Use the real function saved at import.
        with patch.object(fetch.subprocess, "run", return_value=proc):
            with self.assertRaises((fetch.Unavailable, RuntimeError)):
                real_playlist("sample")

    def test_network_failure_is_not_unavailable(self):
        proc = NS(stdout="", returncode=1, stderr="ERROR: connection timed out")
        with patch.object(fetch.subprocess, "run", return_value=proc):
            try:
                real_captions(A)
            except (fetch.Unavailable, fetch.NoCaptions) as exc:
                self.fail(f"systemic failure classified as {type(exc).__name__}")
            except (RuntimeError, OSError, fetch.RateLimited):
                return
        self.fail("missing network error")

    def test_short_word_is_spoken(self):
        cues = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nNobody left.\n\n"
            "00:00:06.000 --> 00:00:07.000\nNo\n"
        )
        self.assertEqual(clean.vtt_to_text(cues)[0], "Nobody left. No")

    def test_numeric_answer_is_spoken(self):
        cues = (
            "WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.000\nHow many?\n\n"
            "2\n00:00:03.000 --> 00:00:04.000\n42\n"
        )
        self.assertEqual(clean.vtt_to_text(cues)[0], "How many? 42")

    def test_overlap_in_a_rolling_cue(self):
        cues = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\nWe<00:00:01.000><c> took</c> the train\n\n"
            "00:00:02.000 --> 00:00:05.000\nthe train to Rome.\n"
        )
        self.assertEqual(clean.vtt_to_text(cues)[0], "We took the train to Rome.")

    def test_plain_text_export_uses_media(self):
        self.prepare()
        body = fmt.build_document("Interview", A, "Body", "test")
        self.api.get_media.return_value.execute.return_value = body.encode()
        self.api.export.return_value.execute.side_effect = RuntimeError("wrong route for txt")
        out = self.root / "out"
        self.cli(export, "--manifest", self.mc, "--out", out, "--apply")
        self.assertEqual([p.read_text(encoding="utf-8") for p in out.glob("*.txt")], [body])
        self.api.export.assert_not_called()

    def test_only_docs_are_sent_to_docs(self):
        self.add_file()
        with (
            patch.object(config, "load", return_value=self.cfg),
            patch.object(normalize_typography, "list_docs", return_value=self.files),
        ):
            self.cli(normalize_typography)
        self.docs.documents.return_value.get.return_value.execute.assert_not_called()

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
        self.assertTrue(str(Path(dedupe.__file__).resolve()) in cmd or "tools.dedupe" in cmd, cmd)


real_playlist, real_captions = fetch.playlist, fetch.captions

if __name__ == "__main__":
    unittest.main()
