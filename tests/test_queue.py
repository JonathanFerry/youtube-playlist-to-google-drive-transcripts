"""run_queue: settings per job, checked up front, never written to disk."""

from __future__ import annotations

import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from tests.support import (
    BASE_CFG,
    MOCK_CFG,
    PLAYLIST,
    Base,
    MockedServices,
)
from yt2drive import queue as run_queue
from yt2drive import sync as run
from yt2drive.pipeline import lock

GOOD_JOB = '[[job]]\nname = "One"\nfolder_id = "FOLDER0001"\nplaylist_url = "{P}"\n'
THREE_JOBS = (
    GOOD_JOB
    + '[[job]]\nname = "Two"\nfolder_id = "FOLDER0002"\nplaylist_url = "{P}2"\n'
    + '[[job]]\nname = "Three"\nfolder_id = "FOLDER0003"\nplaylist_url = "{P}3"\n'
)


class Queue(Base):
    """Settings per job, never written to disk."""

    def setUp(self):
        super().setUp()
        self.cfgfile = self.root / "config.toml"
        self.cfgfile.write_text(BASE_CFG, encoding="utf-8")
        self.original = self.cfgfile.read_bytes()
        self.enterContext(patch.object(run_queue, "CONFIG_DIR", self.root))
        self.enterContext(patch.object(run_queue, "STATE_DIR", self.root))
        self.jobs = self.root / "jobs.toml"
        self.enterContext(patch.object(run_queue, "JOBS_PATH", self.jobs))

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
            return NS(returncode=codes.pop(0) if codes else 0)

        with patch.object(run_queue.subprocess, "run", side_effect=child):
            rc = self.cli(run_queue, "--apply", *extra)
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
        cmd = run_queue.child_command(job, base)
        self.assertEqual(cmd[2:4], ["-m", run_queue.SYNC_MODULE])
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
                self.assertNotIn(self.cli(run_queue), (0, None))

    def test_bad_base_account_is_refused_before_any_run(self):
        self.cfgfile.write_text(BASE_CFG.replace('"home"', '"home account"'), encoding="utf-8")
        text = (
            GOOD_JOB
            + '[[job]]\nname = "Two"\naccount = "work"\nfolder_id = "FOLDER0002"\nplaylist_url = "{P}"\n'
        )
        rc, seen = self.run_children(text)
        self.assertEqual(seen, [])
        self.assertIn("job 1 (One)", str(rc))
        self.assertIn("home account", str(self.cli(run_queue)))

    def test_file_format_is_read_as_config_toml_reads_it(self):
        rc, seen = self.run_children(
            GOOD_JOB.replace("[[job]]\n", '[[job]]\nfile_format = " GDoc "\n')
        )
        self.assertEqual((rc, [s.file_format for s in seen]), (0, ["gdoc"]))

    def test_a_job_specific_failure_does_not_stop_the_queue(self):
        for code in (run.EXIT_UNUSABLE, run.EXIT_LOCKED):
            with self.subTest(code):
                rc, seen = self.run_children(THREE_JOBS, [code, 4, 0])
                self.assertEqual((rc, len(seen)), (run_queue.EXIT_UNUSABLE, 3))
                summary = self.out.getvalue().split("QUEUE SUMMARY")[-1]
                self.assertIn(f"One               0 entries   FAILED (exit {code}): ", summary)
                self.assertIn(run_queue.outcome(code), summary)
                self.assertIn("Two               0 entries   finished with failures", summary)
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
                self.assertEqual((rc, len(seen)), (run_queue.EXIT_STOPPED, 2))
                summary = self.out.getvalue().split("QUEUE SUMMARY")[-1]
                self.assertIn(f"Two               0 entries   FAILED (exit {code}): ", summary)
                self.assertIn("not started: Three", summary)
                self.assertIn("queue stopped: Two exited", summary)
                self.assertIn("QUEUE STOPPED at job 2/3", self.out.getvalue())

    def test_ctrl_c_stops_the_queue_with_a_summary(self):
        self.jobs.write_text(THREE_JOBS.replace("{P}", PLAYLIST), encoding="utf-8")
        runs = [NS(returncode=0), KeyboardInterrupt()]
        with patch.object(run_queue.subprocess, "run", side_effect=runs):
            rc = self.cli(run_queue, "--apply")
        self.assertEqual(rc, run_queue.EXIT_STOPPED)
        summary = self.out.getvalue().split("QUEUE SUMMARY")[-1]
        self.assertIn("not started: Two, Three", summary)
        self.assertIn("queue stopped: interrupted (Ctrl-C)", summary)

    def test_the_queue_knows_syncs_exit_codes(self):
        for name in ("OK", "START", "STOPPED", "LOCKED", "PARTIAL", "UNSAVED", "UNUSABLE"):
            self.assertEqual(getattr(run_queue, "EXIT_" + name), getattr(run, "EXIT_" + name))

    def test_wait_for_pid_waits_until_the_process_is_gone(self):
        with (
            patch.object(lock, "_pid_alive", side_effect=[True, True, False]) as alive,
            patch.object(run_queue.time, "sleep") as sleep,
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
            patch.object(run_queue.time, "sleep") as sleep,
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
        with patch.object(run_queue.subprocess, "run", return_value=NS(returncode=0)):
            run_queue.run_job(job, 1, 1)
        self.assertEqual(self.cfgfile.read_text(), MOCK_CFG)

    def test_queue_profile_does_not_carry_over(self):
        seen = []

        def child(cmd, *args, **kwargs):
            # Settings travel on the child's command line; config.toml is
            # never rewritten.
            seen.append(cmd[cmd.index("--account") + 1])
            return NS(returncode=0)

        with patch.object(run_queue.subprocess, "run", side_effect=child):
            run_queue.run_job(
                dict(name="A", account="work", playlist_url="one", folder_id="F1"), 1, 2
            )
            run_queue.run_job(dict(name="B", playlist_url="two", folder_id="F2"), 2, 2)
        self.assertEqual(seen, ["work", "home"])
