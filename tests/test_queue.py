"""The queue: settings per job, checked up front, never written to disk."""

from __future__ import annotations

import io
import sys
import unittest
from unittest.mock import patch

import pytest

from tests.support import (
    BASE_CFG,
    MOCK_CFG,
    PLAYLIST,
    VTT,
    Base,
    MockedServices,
)
from yt2drive import queue as queue_mod
from yt2drive import sync as run
from yt2drive.pipeline import lock

GOOD_JOB = '[[job]]\nname = "One"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n'
THREE_JOBS = (
    GOOD_JOB
    + '[[job]]\nname = "Two"\nfolder_id = "FOLDER0002"\nplaylist_url = "{P}2"\n'
    + '[[job]]\nname = "Three"\nfolder_id = "FOLDER0003"\nplaylist_url = "{P}3"\n'
)


class FakeProc:
    """A job's process for subprocess.Popen: exits with returncode, or is
    interrupted by Ctrl-C while the queue waits for it."""

    def __init__(self, returncode=0, interrupt=False, exits=True):
        self.returncode, self.interrupt, self.exits = returncode, interrupt, exits
        self.signals: list = []
        self.waits: list = []
        self.killed = False

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.interrupt:
            self.interrupt = False
            raise KeyboardInterrupt
        if not self.exits and not self.killed:
            raise queue_mod.subprocess.TimeoutExpired("sync", timeout)
        return self.returncode

    def poll(self):
        return None if not self.exits and not self.killed else self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)

    def terminate(self):
        self.signals.append("terminate")

    def kill(self):
        self.killed = True


class Queue(Base):
    """Settings per job, never written to disk."""

    def setUp(self):
        super().setUp()
        self.cfgfile = self.root / "config.toml"
        self.cfgfile.write_text(BASE_CFG, encoding="utf-8")
        self.original = self.cfgfile.read_bytes()
        self.enterContext(patch.object(queue_mod, "CONFIG_DIR", self.root))
        self.enterContext(patch.object(queue_mod, "STATE_DIR", self.root))
        self.jobs = self.root / "jobs.toml"
        self.enterContext(patch.object(queue_mod, "JOBS_PATH", self.jobs))

    def run_children(self, jobs_text, returncodes=None, extra=()):
        self.jobs.write_text(jobs_text.replace("{P}", PLAYLIST), encoding="utf-8")
        seen, codes = [], list(returncodes or [])

        def child(cmd, *a, **kw):
            args = run.argparse.ArgumentParser()
            for opt in (
                "--manifest",
                "--account",
                "--account-email",
                "--playlist-url",
                "--folder-id",
                "--file-format",
            ):
                args.add_argument(opt)
            args.add_argument("--apply", action="store_true")
            ns, _ = args.parse_known_args(cmd[3:])
            seen.append(ns)
            return FakeProc(codes.pop(0) if codes else 0)

        with patch.object(queue_mod.subprocess, "Popen", side_effect=child):
            rc = self.cli(queue_mod, "--apply", *extra)
        return rc, seen

    def test_work_home_work(self):
        rc, seen = self.run_children(
            '[[job]]\nname = "One"\naccount = "work"\nemail = "w@example.com"\n'
            'folder_id = "FOLDER0001"\nplaylist_url = "{P}1"\n'
            '[[job]]\nname = "Two"\nfolder_id = "FOLDER0002"\nplaylist_url = "{P}2"\n'
            '[[job]]\nname = "Three"\naccount = "work"\nfolder_id = "FOLDER0003"\nplaylist_url = "{P}3"\n'
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [(s.account, s.account_email, s.folder_id, s.manifest, s.file_format) for s in seen],
            [
                ("work", "w@example.com", "FOLDER0001", "one.json", "md"),
                ("home", "me@example.com", "FOLDER0002", "two.json", "md"),
                ("work", "", "FOLDER0003", "three.json", "md"),
            ],
        )
        self.assertEqual(self.cfgfile.read_bytes(), self.original)

    def child_config(self, job: dict):
        """The config a queue child ends up with, through sync's own parser."""
        base = run.config_mod.load(self.cfgfile)
        cmd = queue_mod.child_command(job, base)
        self.assertEqual(cmd[2:4], ["-m", queue_mod.SYNC_MODULE])
        return run.load_config(run.parse_args(cmd[4:]), self.cfgfile)

    def test_child_settings_for_each_kind_of_job(self):
        job = {"name": "One", "folder_id": "FOLDER0001", "playlist_url": PLAYLIST + "1"}
        cases = [
            # (job fields, account, email the child checks)
            ({}, "home", "me@example.com"),
            ({"account": "work"}, "work", ""),
            ({"account": "work", "email": "W@example.com"}, "work", "w@example.com"),
            ({"email": ""}, "home", ""),
            ({"account": "home"}, "home", "me@example.com"),
        ]
        for fields, account, email in cases:
            with self.subTest(fields):
                cfg = self.child_config({**job, **fields})
                self.assertEqual((cfg.account, cfg.account_email), (account, email))
                self.assertEqual(cfg.folder_id, "FOLDER0001")

    def test_direct_run_for_another_account_drops_the_base_email(self):
        cfg = run.load_config(run.parse_args(["--account", "work"]), self.cfgfile)
        self.assertEqual((cfg.account, cfg.account_email), ("work", ""))
        cfg = run.load_config(run.parse_args([]), self.cfgfile)
        self.assertEqual((cfg.account, cfg.account_email), ("home", "me@example.com"))

    def test_config_unchanged_after_a_failed_job(self):
        rc, seen = self.run_children(
            '[[job]]\nname = "One"\naccount = "work"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}1"\n'
            '[[job]]\nname = "Two"\nfolder_id = "FOLDER0002"\nplaylist_url = "{P}2"\n',
            [2],
        )
        self.assertEqual((rc, len(seen)), (2, 1))
        self.assertEqual(self.cfgfile.read_bytes(), self.original)

    def test_partial_job_does_not_stop_the_queue(self):
        rc, seen = self.run_children(
            '[[job]]\nname = "One"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}1"\n'
            '[[job]]\nname = "Two"\nfolder_id = "FOLDER0002"\nplaylist_url = "{P}2"\n',
            [4, 0],
        )
        self.assertEqual((rc, len(seen)), (4, 2))

    def test_bad_jobs_are_refused_before_any_run(self):
        bad = {
            "duplicate name": '[[job]]\nname = "One"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n'
            '[[job]]\nname = "one"\nfolder_id = "FOLDER0002"\nplaylist_url = "{P}"\n',
            "shared folder": '[[job]]\nname = "One"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n'
            '[[job]]\nname = "Two"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n',
            "token name": '[[job]]\nname = "token-work"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n',
            "credentials name": '[[job]]\nname = "Credentials"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n',
            "default manifest name": '[[job]]\nname = "manifest"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n',
            "path in name": '[[job]]\nname = "../x"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n',
            "missing folder": '[[job]]\nname = "One"\nplaylist_url = "{P}"\n',
            "unknown key": '[[job]]\nname = "One"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n'
            "delete_removed = true\n",
            "folder path": '[[job]]\nname = "One"\nfolder_id = "../FOLDER0001"\nplaylist_url = "{P}"\n',
            "option as url": '[[job]]\nname = "One"\nfolder_id = "FOLDER0001"\n'
            'playlist_url = "--exec=touch x"\n',
            "unknown format": GOOD_JOB + '[[job]]\nname = "Two"\nfolder_id = "FOLDER0002"\n'
            'playlist_url = "{P}"\nfile_format = "docx"\n',
            "account with a space": GOOD_JOB + '[[job]]\nname = "Two"\nfolder_id = "FOLDER0002"\n'
            'playlist_url = "{P}"\naccount = "work account"\n',
            "account as a path": GOOD_JOB + '[[job]]\nname = "Two"\nfolder_id = "FOLDER0002"\n'
            'playlist_url = "{P}"\naccount = "../work"\n',
        }
        for label, text in bad.items():
            with self.subTest(label):
                rc, seen = self.run_children(text)
                self.assertNotIn(rc, (0, None))
                self.assertEqual(seen, [])
                # The dry run refuses the same jobs.
                self.assertNotIn(self.cli(queue_mod), (0, None))

    def test_bad_base_account_is_refused_before_any_run(self):
        self.cfgfile.write_text(BASE_CFG.replace('"home"', '"home account"'), encoding="utf-8")
        text = (
            GOOD_JOB
            + '[[job]]\nname = "Two"\naccount = "work"\nfolder_id = "FOLDER0002"\nplaylist_url = "{P}"\n'
        )
        rc, seen = self.run_children(text)
        self.assertEqual(seen, [])
        self.assertIn("job 1 (One)", str(rc))
        self.assertIn("home account", str(self.cli(queue_mod)))

    def test_file_format_is_read_as_config_toml_reads_it(self):
        rc, seen = self.run_children(
            GOOD_JOB.replace("[[job]]\n", '[[job]]\nfile_format = " GDoc "\n')
        )
        self.assertEqual((rc, [s.file_format for s in seen]), (0, ["gdoc"]))

    def test_a_job_specific_failure_does_not_stop_the_queue(self):
        for code in (run.EXIT_UNUSABLE, run.EXIT_LOCKED):
            with self.subTest(code):
                rc, seen = self.run_children(THREE_JOBS, [code, 4, 0])
                self.assertEqual((rc, len(seen)), (queue_mod.EXIT_UNUSABLE, 3))
                summary = self.out.getvalue().split("QUEUE SUMMARY")[-1]
                self.assertIn(f"One               0 entries   FAILED (exit {code}): ", summary)
                self.assertIn(queue_mod.outcome(code), summary)
                self.assertIn(
                    "Two               0 entries   some videos failed; retried next run", summary
                )
                self.assertIn("Three             0 entries   ok", summary)
                self.assertIn("failed: One\n", summary)
                self.assertNotIn("not started", summary)

    def test_a_systemic_failure_stops_the_queue(self):
        # 1: sign-in, account check, missing yt-dlp; 2: throttling, quota,
        # network; 5: manifest not saved; then killed by a signal (POSIX)
        # and Ctrl-C (Windows STATUS_CONTROL_C_EXIT).
        for code in (1, 2, 5, -2, 0xC000013A):
            with self.subTest(code):
                rc, seen = self.run_children(THREE_JOBS, [0, code, 0])
                self.assertEqual((rc, len(seen)), (queue_mod.EXIT_STOPPED, 2))
                summary = self.out.getvalue().split("QUEUE SUMMARY")[-1]
                self.assertIn(f"Two               0 entries   FAILED (exit {code}): ", summary)
                self.assertIn("not started: Three", summary)
                self.assertIn("queue stopped: Two exited", summary)
                self.assertIn("QUEUE STOPPED at job 2/3", self.out.getvalue())

    def test_per_video_failures_in_one_job_do_not_stop_the_queue(self):
        # Each job runs the real sync against the in-memory Drive. Job One
        # has five new premieres, which trip the breaker; nothing says
        # YouTube or Drive is failing, so its sync exits 4 and job Two runs.
        self.drive.folders.update({"FOLDER0001": "One", "FOLDER0002": "Two"})
        premieres = [f"p{n:010d}" for n in range(5)]
        lists = {
            PLAYLIST + "1": [run.fetch.Video("a1234567890", "Talk")]
            + [run.fetch.Video(v, "Upcoming") for v in premieres],
            PLAYLIST + "2": [run.fetch.Video("b1234567890", "Two's new video")],
        }

        def captions(video_id, cookies):
            if video_id in premieres:
                raise run.fetch.FetchFailed(f"ERROR: [youtube] {video_id}: Premieres in 3 days")
            return VTT

        codes = []

        def child(cmd, *a, **kw):
            args = run.parse_args(cmd[4:])
            cfg = run.config_mod.Config(
                args.playlist_url, "", args.folder_id, "txt", "home", False, True, 60
            )
            result = run.sync(args, cfg, False)
            codes.append(result.exit_code)
            return FakeProc(result.exit_code)

        self.jobs.write_text(
            (
                '[[job]]\nname = "One"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}1"\n'
                '[[job]]\nname = "Two"\nfolder_id = "FOLDER0002"\nplaylist_url = "{P}2"\n'
            ).replace("{P}", PLAYLIST),
            encoding="utf-8",
        )
        with (
            patch.object(run, "drive_service", return_value=self.drive),
            patch.object(run, "docs_service", return_value=self.docs),
            patch.object(run.fetch, "playlist", side_effect=lambda url, c: list(lists[url])),
            patch.object(run.fetch, "captions", side_effect=captions),
            patch.object(queue_mod.subprocess, "Popen", side_effect=child),
        ):
            rc = self.cli(queue_mod, "--apply")
        self.assertEqual(codes, [run.EXIT_PARTIAL, run.EXIT_OK])
        self.assertEqual(rc, queue_mod.EXIT_PARTIAL)
        self.assertIn("b1234567890", (self.root / "two.json").read_text())
        out = self.out.getvalue()
        self.assertIn("RUN STOPPED AFTER REPEATED PER-VIDEO FAILURES", out)
        self.assertNotIn("QUEUE STOPPED", out)
        summary = out.split("QUEUE SUMMARY")[-1]
        self.assertIn("One               6 entries   some videos failed; retried next run", summary)
        self.assertIn("Two               1 entries   ok", summary)
        self.assertNotIn("throttling", summary)

    def test_ctrl_c_stops_the_queue_with_a_summary(self):
        self.jobs.write_text(THREE_JOBS.replace("{P}", PLAYLIST), encoding="utf-8")
        interrupted = FakeProc(queue_mod.EXIT_INTERRUPTED, interrupt=True)
        with (
            patch.object(queue_mod.subprocess, "Popen", side_effect=[FakeProc(0), interrupted]),
            patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            rc = self.cli(queue_mod, "--apply")
        self.assertEqual(rc, queue_mod.EXIT_INTERRUPTED)
        summary = self.out.getvalue().split("QUEUE SUMMARY")[-1]
        # The interrupted job started, and may have written to Drive.
        self.assertIn("Two               0 entries   INTERRUPTED (Ctrl-C)", summary)
        self.assertIn("not started: Three\n", summary)
        self.assertNotIn("failed:", summary)
        self.assertIn("queue stopped: interrupted (Ctrl-C)", summary)
        self.assertIn("QUEUE STOPPED at job 2/3: Two was interrupted.", self.out.getvalue())
        # The job was waited for, so it could release its lock; it exited by itself.
        self.assertEqual(interrupted.waits, [None, queue_mod.CHILD_GRACE])
        self.assertEqual((interrupted.signals, interrupted.killed), ([], False))
        self.assertNotIn("Traceback", err.getvalue())

    def test_ctrl_c_on_the_first_job(self):
        self.jobs.write_text(THREE_JOBS.replace("{P}", PLAYLIST), encoding="utf-8")
        with patch.object(
            queue_mod.subprocess, "Popen", side_effect=[FakeProc(130, interrupt=True)]
        ):
            rc = self.cli(queue_mod, "--apply")
        self.assertEqual(rc, queue_mod.EXIT_INTERRUPTED)
        summary = self.out.getvalue().split("QUEUE SUMMARY")[-1]
        self.assertIn("One               0 entries   INTERRUPTED (Ctrl-C)", summary)
        self.assertIn("not started: Two, Three\n", summary)

    def test_ctrl_c_outside_a_job_is_one_line(self):
        self.jobs.write_text(THREE_JOBS.replace("{P}", PLAYLIST), encoding="utf-8")
        with (
            patch.object(lock, "_pid_alive", side_effect=KeyboardInterrupt),
            patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            rc = self.cli(queue_mod, "--apply", "--wait-for-pid", "4242")
        self.assertEqual(rc, 130)
        self.assertEqual(err.getvalue().strip(), "yt2drive queue: interrupted (Ctrl-C).")

    def test_a_job_that_does_not_stop_is_signalled_then_ended(self):
        stuck = FakeProc(exits=False)
        with patch.object(queue_mod.os, "name", "posix"):
            queue_mod.stop_child(stuck)
        self.assertEqual(stuck.signals, [queue_mod.signal.SIGINT])
        stuck = FakeProc(exits=False, interrupt=True)
        with (
            patch.object(queue_mod.subprocess, "Popen", return_value=stuck),
            patch.object(queue_mod.os, "name", "nt"),
            self.assertRaises(KeyboardInterrupt),
        ):
            queue_mod.run_child(["sync"])
        self.assertEqual(stuck.signals, ["terminate"])
        self.assertTrue(stuck.killed)

    def test_jobs_of_the_wrong_shape_are_refused_before_any_run(self):
        for label, text, why in (
            ("not a table", "job = [1]\n", "job 1: not a table"),
            ("an account that is a number", GOOD_JOB + "account = 5\n", "account must be a string"),
        ):
            with self.subTest(label):
                rc, seen = self.run_children(text)
                self.assertIn(why, str(rc))
                self.assertEqual(seen, [])

    def test_without_jobs_nothing_runs(self):
        with patch.object(queue_mod.subprocess, "Popen") as start:
            self.assertIn("missing", str(self.cli(queue_mod, "--apply")))
            self.jobs.write_text("", encoding="utf-8")
            self.assertEqual(self.cli(queue_mod, "--apply"), 1)
        start.assert_not_called()

    def test_a_dry_run_lists_the_jobs_and_starts_none(self):
        self.jobs.write_text(GOOD_JOB.replace("{P}", PLAYLIST), encoding="utf-8")
        with patch.object(queue_mod.subprocess, "Popen") as start:
            self.assertEqual(self.cli(queue_mod), 0)
        start.assert_not_called()
        self.assertIn("1 jobs queued", self.out.getvalue())

    def test_the_queue_knows_syncs_exit_codes(self):
        for name in ("OK", "START", "STOPPED", "LOCKED", "PARTIAL", "UNSAVED", "UNUSABLE"):
            self.assertEqual(getattr(queue_mod, "EXIT_" + name), getattr(run, "EXIT_" + name))

    def test_wait_for_pid_waits_until_the_process_is_gone(self):
        with (
            patch.object(lock, "_pid_alive", side_effect=[True, True, False]) as alive,
            patch.object(queue_mod.time, "sleep") as sleep,
        ):
            rc, seen = self.run_children(
                '[[job]]\nname = "One"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n',
                extra=("--wait-for-pid", "4242"),
            )
        self.assertEqual((rc, len(seen)), (0, 1))
        alive.assert_called_with(4242)
        self.assertEqual(sleep.call_count, 2)

    @unittest.skipIf(sys.platform == "win32", "probes with POSIX signal 0")
    def test_wait_for_pid_waits_for_another_users_process(self):
        probes = [PermissionError(), PermissionError(), ProcessLookupError()]
        with (
            patch.object(lock.os, "kill", side_effect=probes) as kill,
            patch.object(queue_mod.time, "sleep") as sleep,
        ):
            rc, seen = self.run_children(
                '[[job]]\nname = "One"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n',
                extra=("--wait-for-pid", "4242"),
            )
        self.assertEqual((rc, len(seen)), (0, 1))
        self.assertEqual(kill.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_malformed_config_stops_the_queue(self):
        self.cfgfile.write_text("[auth\n", encoding="utf-8")
        rc, seen = self.run_children(
            '[[job]]\nname = "One"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n'
        )
        self.assertNotIn(rc, (0, None))
        self.assertEqual(seen, [])


class QueueSettings(MockedServices):
    """Job settings travel on the child's command line."""

    def test_job_settings_stay_local(self):
        job = {"name": "A", "account": "work", "playlist_url": "one", "folder_id": "F1"}
        with patch.object(queue_mod.subprocess, "Popen", return_value=FakeProc(0)):
            queue_mod.run_job(job, 1, 1)
        self.assertEqual(self.cfgfile.read_text(), MOCK_CFG)

    def test_queue_profile_does_not_carry_over(self):
        seen = []

        def child(cmd, *args, **kwargs):
            # Settings travel on the child's command line; config.toml is
            # never rewritten.
            seen.append(cmd[cmd.index("--account") + 1])
            return FakeProc(0)

        with patch.object(queue_mod.subprocess, "Popen", side_effect=child):
            queue_mod.run_job(
                dict(name="A", account="work", playlist_url="one", folder_id="F1"), 1, 2
            )
            queue_mod.run_job(dict(name="B", playlist_url="two", folder_id="F2"), 2, 2)
        self.assertEqual(seen, ["work", "home"])


def test_any_job_name_but_a_reserved_one_is_accepted():
    # No name is set aside for one person's setup; "production" is a name like any other.
    for name in ("production", "Talks_2026", "config-talks"):
        job = {"name": name, "folder_id": "FOLDER0001", "playlist_url": PLAYLIST}
        assert queue_mod.validate_jobs([job])[0]["name"] == name
    for name in ("manifest", "Config", "jobs", "credentials", "token-work", "client_secret_x"):
        job = {"name": name, "folder_id": "FOLDER0001", "playlist_url": PLAYLIST}
        with pytest.raises(SystemExit, match="cannot be used as a manifest name"):
            queue_mod.validate_jobs([job])
