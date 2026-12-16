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
from types import SimpleNamespace as NS
from unittest.mock import patch

import run
import run_queue
from pipeline import auth, config, fetch, lock
from pipeline import drive as drive_mod
from pipeline import format as fmt
from pipeline import manifest as mf
from tests.fakes import DOC_MIME, FakeDocs, FakeDrive
from tools import (
    audit,
    bootstrap,
    convert_to_markdown,
    dedupe,
    export,
    normalize_typography,
    rename_to_titles,
    status,
)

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
        self.enterContext(patch.object(lock, "LOCK_DIR", self.root / ".locks"))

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
        self.enterContext(patch.object(dedupe, "STATE_DIR", self.root))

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
        self.enterContext(
            patch.object(bootstrap, "playlist_titles", side_effect=lambda *a: self.titles)
        )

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
        bad = (
            txt("One", A)
            .replace(f"Video ID: {A}", "Video ID: 1234567890")
            .replace(f"v={A}", "v=1234567890")
        )
        self.drive.add("One.txt", bad)
        self.titles = {"one": A}
        self.cli(bootstrap, "--apply")
        self.assertEqual(self.entries(), {})
        self.assertIn("suggested only", self.out.getvalue())
        self.cli(bootstrap, "--apply", "--accept-title-matches")
        self.assertIn(A, self.entries())

    def test_first_run_after_bootstrap_renames_nothing(self):
        self.drive.add("One.txt", txt("One", A))
        self.drive.add("Two.md", txt("Two", B, builder=fmt.build_markdown), "text/markdown")
        self.cli(bootstrap, "--apply")
        self.assertEqual({e["title"] for e in self.entries().values()}, {"One", "Two"})
        before = {fid: dict(f) for fid, f in self.drive.store.items()}
        videos = [fetch.Video(A, "One"), fetch.Video(B, "Two")]
        cfg = config.Config("p", "", "F", "md", "home", False, True, 60)
        with (
            patch.object(run, "drive_service", return_value=self.drive),
            patch.object(run, "docs_service", return_value=self.docs),
            patch.object(run.fetch, "playlist", return_value=videos),
            patch.object(run.time, "sleep"),
        ):
            rc = run._run(NS(manifest="manifest.json", limit=0, apply=True), cfg, False)
        self.assertEqual(rc, 0)
        self.assertEqual(self.drive.store, before)
        self.assertNotIn("Renamed", self.out.getvalue())

    def test_existing_record_is_kept(self):
        self.manifest([(A, "orig")], name="manifest.json")
        self.drive.add("One.txt", txt("One", A))
        self.cli(bootstrap, "--apply")
        self.assertEqual(self.entries()[A]["drive_file_id"], "orig")


BASE_CFG = (
    '[auth]\naccount = "home"\nemail = "me@example.com"\n'
    '[source]\nplaylist_url = "https://www.youtube.com/playlist?list=PLbase"\n'
    '[destination]\nfolder_id = "BASEFOLDER"\nfile_format = "md"\n'
    "[behaviour]\nsync_renames = true\n"
)


PLAYLIST = "https://www.youtube.com/playlist?list=PL"
FID = "FOLDER0001"


class Queue(Base):
    """Review items 07 and 08: settings per job, never written to disk."""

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
                ("work", None, "FOLDER0003", "three.json", "md"),
            ],
        )
        self.assertEqual(self.cfgfile.read_bytes(), self.original)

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
        }
        for label, text in bad.items():
            with self.subTest(label):
                rc, seen = self.run_children(text)
                self.assertNotIn(rc, (0, None))
                self.assertEqual(seen, [])

    @unittest.skipIf(sys.platform == "win32", "--wait-for-pid is POSIX only")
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


class ConfigValues(Base):
    def load(self, extra, **overrides):
        path = self.root / "c.toml"
        path.write_text(BASE_CFG.replace("sync_renames = true\n", "") + extra, encoding="utf-8")
        return config.load(path, **overrides)

    def test_real_booleans_load(self):
        self.assertFalse(self.load("").delete_removed)
        self.assertTrue(self.load("").sync_renames)
        self.assertFalse(self.load("sync_renames = false\n").sync_renames)

    def test_bad_values_stop(self):
        for extra in (
            'rate_limit_per_minute = "20"\n',
            "rate_limit_per_minute = 0\n",
            "rate_limit_per_minute = true\n",
            "delete_removed = true\n",
            'delete_removed = "no"\n',
        ):
            with self.subTest(extra), self.assertRaises(SystemExit):
                self.load(extra)

    def test_identifiers_are_checked(self):
        for extra in (
            {"folder_id": "../x"},
            {"folder_id": "x' or name contains '"},
            {"playlist_url": "--exec=x"},
            {"playlist_url": "https://example.com/playlist?list=PL1"},
        ):
            with self.subTest(extra), self.assertRaises(SystemExit):
                self.load("", **extra)

    def test_real_identifiers_pass(self):
        for url in (
            "https://www.youtube.com/playlist?list=PLx_y-1",
            "https://youtube.com/playlist?list=PLx&si=abc",
            "https://m.youtube.com/watch?v=aBcDeFgHiJk&list=PLx&index=2",
            "https://music.youtube.com/playlist?list=OLAKx",
        ):
            with self.subTest(url):
                self.assertEqual(self.load("", playlist_url=url).playlist_url, url)
        fid = "1AbC-dEf_GhIjKlMnOpQrStUvWxYz0123"
        self.assertEqual(self.load("", folder_id=fid).folder_id, fid)

    def test_overrides_do_not_touch_the_file(self):
        path = self.root / "c.toml"
        path.write_text(BASE_CFG, encoding="utf-8")
        cfg = config.load(path, account="work", folder_id="OTHERFOLDER")
        self.assertEqual((cfg.account, cfg.folder_id), ("work", "OTHERFOLDER"))
        self.assertEqual(path.read_text(encoding="utf-8"), BASE_CFG)


class Paths(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict("os.environ", {"YT2DRIVE_HOME": ""}))

    def test_existing_setup_in_the_checkout_keeps_working(self):
        from pipeline import paths

        for name in ("config.toml", "credentials.json", "token-work.json", "manifest.json"):
            with self.subTest(name):
                (self.repo / name).write_text("x")
                self.assertEqual(paths.resolve(self.repo), (self.repo, self.repo))
                (self.repo / name).unlink()

    def test_new_install_uses_the_user_directories(self):
        from pipeline import paths

        config_dir, state_dir = paths.resolve(self.repo)
        self.assertNotEqual(config_dir, self.repo)
        self.assertEqual(config_dir.name, paths.APP)
        self.assertEqual(state_dir.name, paths.APP)

    def test_environment_variable_wins(self):
        from pipeline import paths

        (self.repo / "config.toml").write_text("x")
        home = self.repo / "elsewhere"
        with patch.dict("os.environ", {"YT2DRIVE_HOME": str(home)}):
            self.assertEqual(paths.resolve(self.repo), (home, home))

    def test_token_directory_is_private(self):
        from pipeline import paths

        target = self.repo / "a" / "b"
        paths.ensure_dir(target, private=True)
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)


class TokenScopes(unittest.TestCase):
    """A token granted the older, larger scope set refreshes without consent."""

    def test_existing_token_refreshes_without_a_new_consent(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old_scopes = auth.SCOPES + ["https://www.googleapis.com/auth/drive.metadata.readonly"]
        token = root / "token.json"
        token.write_text(
            json.dumps(
                {
                    "token": "old",
                    "refresh_token": "r",
                    "client_id": "c",
                    "client_secret": "s",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "scopes": old_scopes,
                    "expiry": "2020-01-01T00:00:00Z",
                }
            )
        )
        sent = []

        def transport(url, method="GET", body=None, headers=None, **_):
            sent.append(body)
            return NS(
                status=200,
                headers={},
                data=json.dumps(
                    {"access_token": "new", "expires_in": 3600, "scope": " ".join(old_scopes)}
                ).encode(),
            )

        self.enterContext(patch.object(auth, "_TOKEN_PATH", token))
        self.enterContext(patch.object(auth, "_profile", "default"))
        self.enterContext(patch.object(auth, "Request", return_value=transport))
        self.enterContext(
            patch.object(auth, "InstalledAppFlow", side_effect=AssertionError("consent prompt"))
        )
        creds = auth.get_credentials()
        self.assertEqual(creds.token, "new")
        self.assertEqual(len(sent), 1)
        from urllib.parse import parse_qs

        scope = parse_qs(sent[0].decode())["scope"][0]
        self.assertEqual(sorted(scope.split()), sorted(old_scopes))
        self.assertEqual(json.loads(token.read_text())["token"], "new")


class Identity(Base):
    """A run that expects one email refuses a token for another."""

    def test_wrong_signed_in_account_refuses_before_writing(self):
        cfg = config.Config(
            "p", "", "F", "txt", "work", False, True, 60, account_email="someone.else@example.com"
        )
        args = NS(manifest="m.json", limit=0, apply=True)
        with (
            patch.object(run, "drive_service", return_value=self.drive),
            patch.object(run, "docs_service", return_value=self.docs),
            patch.object(run.fetch, "playlist") as listing,
        ):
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


VTT = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nOne small step.\n"


class Pipeline(Base):
    """Review items 04, 05, 11: one file per video, honest results."""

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

    def test_two_created_files_stop_for_review(self):
        for _ in range(2):
            self.drive.add("Interview.txt", txt("Interview", A), props={drive_mod.APP_VIDEO_KEY: A})
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 4)
        self.assertEqual(self.drive.creates, 0)
        self.assertIn("review the folder", self.row()["note"])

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
            self.assertEqual(run._run(self.args, self.cfg("txt"), False), 1)
        self.assertFalse((self.root / "m.json").exists())

    def test_rename_uses_each_files_own_format(self):
        self.assertEqual(run._run(self.args, self.cfg("txt"), False), 0)
        self.videos[0] = fetch.Video(A, "Interview, renamed")
        # The configured format changed to gdoc; the stored file is still .txt.
        self.assertEqual(run._run(self.args, self.cfg("gdoc"), False), 0)
        f = self.drive.store[self.row()["drive_file_id"]]
        self.assertEqual(f["name"], "Interview, renamed.txt")
        self.assertEqual(self.docs.batches, [])


class Captions(unittest.TestCase):
    """Review item 11: only a statement about the video is 'unavailable'."""

    def run_ytdlp(self, stderr, code=1):
        proc = NS(stdout="", returncode=code, stderr=stderr)
        with patch.object(fetch.subprocess, "run", return_value=proc):
            return fetch.captions(A)

    def test_url_is_never_read_as_an_option(self):
        listing = NS(stdout=f"{A}\tOne\nNA\tBroken\n../x\tBad\n", returncode=0, stderr="")
        with (
            patch.object(fetch.subprocess, "run", return_value=listing) as call,
            redirect_stdout(io.StringIO()),
        ):
            videos = fetch.playlist("--exec=x")
        self.assertEqual(call.call_args[0][0][-2:], ["--", "--exec=x"])
        self.assertEqual(videos, [fetch.Video(A, "One")])
        proc = NS(stdout="", returncode=0, stderr="")
        with (
            patch.object(fetch.subprocess, "run", return_value=proc) as call,
            self.assertRaises(fetch.NoCaptions),
        ):
            fetch.captions(A)
        self.assertEqual(call.call_args[0][0][-2], "--")

    def test_classification(self):
        cases = {
            "ERROR: [youtube] x: Video unavailable. This video has been removed": fetch.Unavailable,
            "ERROR: [youtube] x: Private video. Sign in if you've been granted access": fetch.Unavailable,
            "ERROR: [youtube] x: Sign in to confirm your age": fetch.Unavailable,
            "ERROR: unable to download video data: HTTP Error 429: Too Many Requests": fetch.RateLimited,
            "ERROR: <urlopen error [Errno 8] nodename nor servname provided>": fetch.FetchFailed,
            "ERROR: connection timed out": fetch.FetchFailed,
            "": fetch.FetchFailed,
        }
        for stderr, kind in cases.items():
            with self.subTest(stderr), self.assertRaises(kind):
                self.run_ytdlp(stderr)

    def test_success_without_a_track_is_no_captions(self):
        with self.assertRaises(fetch.NoCaptions):
            self.run_ytdlp("", code=0)

    def test_timeout_is_a_failure(self):
        with patch.object(
            fetch.subprocess, "run", side_effect=fetch.subprocess.TimeoutExpired("yt-dlp", 1)
        ):
            with self.assertRaises(fetch.FetchFailed):
                fetch.captions(A)
            with self.assertRaises(fetch.PlaylistIncomplete):
                fetch.playlist("p")


class Maintenance(Base):
    """Review items 12-14: tools agree on file types; reports read manifests only."""

    def setUp(self):
        super().setUp()
        for mod in (export, normalize_typography, rename_to_titles, convert_to_markdown):
            self.enterContext(patch.object(mod, "drive_service", return_value=self.drive))
            if hasattr(mod, "docs_service"):
                self.enterContext(patch.object(mod, "docs_service", return_value=self.docs))
        for mod in (export, audit, convert_to_markdown):
            self.enterContext(patch.object(mod, "STATE_DIR", self.root))
        for mod in (audit, convert_to_markdown):
            self.enterContext(patch.object(mod, "CONFIG_DIR", self.root))
        self.enterContext(patch.object(export.time, "sleep"))

    def test_export_reads_each_type_and_names_shared_titles_stably(self):
        a = self.drive.add("Interview.txt", txt("Interview", A))
        b = self.drive.add(
            "Interview.md", txt("Interview", B, builder=fmt.build_markdown), "text/markdown"
        )
        c = self.drive.add("Other", txt("Other", C), DOC_MIME)
        m = self.manifest([(A, a), (B, b), (C, c)])
        rows = json.loads(m.read_text())
        rows["entries"][C]["title"] = "Other"
        m.write_text(json.dumps(rows))
        out = self.root / "out"
        self.assertEqual(self.cli(export, "--manifest", m, "--out", out, "--apply"), 0)
        self.assertEqual(
            sorted(p.name for p in out.iterdir()),
            [f"Interview [{A}].txt", f"Interview [{B}].md", "Other.txt"],
        )
        self.assertEqual((out / "Other.txt").read_text(encoding="utf-8"), txt("Other", C))
        # A rerun resumes: nothing is fetched again.
        self.drive.store.clear()
        self.assertEqual(self.cli(export, "--manifest", m, "--out", out, "--apply"), 0)

    def test_export_never_overwrites_another_file(self):
        a = self.drive.add("Interview.txt", txt("Interview", A))
        m = self.manifest([(A, a)])
        out = self.root / "out"
        out.mkdir()
        (out / "Interview.txt").write_text("my own notes", encoding="utf-8")
        self.assertEqual(self.cli(export, "--manifest", m, "--out", out, "--apply"), 1)
        self.assertEqual((out / "Interview.txt").read_text(encoding="utf-8"), "my own notes")
        self.assertEqual([p.name for p in out.iterdir()], ["Interview.txt"])

    def test_export_failure_leaves_no_partial_file(self):
        a = self.drive.add("Interview.txt", txt("Interview", A))
        m = self.manifest([(A, a)])
        out = self.root / "out"
        with patch.object(export.os, "replace", side_effect=OSError("disk full")):
            self.assertEqual(self.cli(export, "--manifest", m, "--out", out, "--apply"), 1)
        self.assertEqual(list(out.iterdir()), [])

    def test_typography_touches_docs_only(self):
        self.drive.add("One.txt", txt("One", A))
        self.drive.add("Two.md", txt("Two", B), "text/markdown")
        d = self.drive.add("Three", txt("Three", C), DOC_MIME)
        cfg = config.Config("p", "", "F", "txt", "home", False, True, 60)
        with (
            patch.object(config, "load", return_value=cfg),
            patch.object(normalize_typography, "audit", return_value=["font"]) as check,
        ):
            self.assertEqual(self.cli(normalize_typography, "--apply"), 0)
        self.assertEqual([c.args[1] for c in check.call_args_list], [d])
        self.assertEqual([fid for fid, _ in self.docs.batches], [d])

    def test_rename_keeps_each_files_type(self):
        self.drive.add("old one.txt", txt("New One", A))
        self.drive.add("old two", txt("New Two", B), DOC_MIME)
        self.drive.add(
            "old three.md", txt("New Three", C, builder=fmt.build_markdown), "text/markdown"
        )
        with patch.object(rename_to_titles.time, "sleep"):
            self.assertEqual(self.cli(rename_to_titles, "--folder-id", "F", "--apply"), 0)
        self.assertEqual(
            sorted(f["name"] for f in self.drive.live()), ["New One.txt", "New Three.md", "New Two"]
        )

    def test_title_line_is_changed_in_the_header_only(self):
        body_line = "He said Title: Interview twice."
        paras = ["Title: Interview\n", f"Video ID: {A}\n", "-" * 60 + "\n", body_line + "\n"]
        content, index = [], 1
        for text in paras:
            content.append(
                {
                    "startIndex": index,
                    "endIndex": index + len(text),
                    "paragraph": {"elements": [{"textRun": {"content": text}}]},
                }
            )
            index += len(text)
        docs = unittest.mock.MagicMock()
        docs.documents().get().execute.return_value = {"body": {"content": content}}
        self.assertTrue(drive_mod.update_title_line(docs, "d1", "Interview", "Renamed"))
        reqs = docs.documents().batchUpdate.call_args.kwargs["body"]["requests"]
        self.assertEqual(reqs[0]["deleteContentRange"]["range"], {"startIndex": 8, "endIndex": 17})
        self.assertEqual(reqs[1]["insertText"], {"location": {"index": 8}, "text": "Renamed"})
        self.assertFalse(drive_mod.update_title_line(docs, "d1", "Not there", "X"))

    def test_convert_needs_a_tracked_file_and_its_own_folder(self):
        tracked = self.drive.add("One.txt", txt("One", A), folder=FID)
        self.drive.add("Stray.txt", txt("Stray", B), folder=FID)
        self.drive.add(
            "Extra.txt", txt("Extra", C).replace("Source:", "Notes: mine\nSource:"), folder=FID
        )
        m = mf.Manifest(self.root / "first.json", FID)
        m.record(mf.Entry(A, mf.COMPLETED, "One", tracked))
        m.save()
        (self.root / "jobs.toml").write_text(
            f'[[job]]\nname = "First"\nfolder_id = "{FID}"\nplaylist_url = "{PLAYLIST}"\n',
            encoding="utf-8",
        )
        cfg = config.Config(PLAYLIST, "", FID, "txt", "home", False, True, 60)
        with (
            patch.object(config, "load", return_value=cfg),
            patch.object(convert_to_markdown.time, "sleep"),
        ):
            rc = self.cli(convert_to_markdown, "--apply")
        self.assertEqual(rc, 1)  # two files need a person
        self.assertEqual(
            sorted(f["name"] for f in self.drive.live(FID)), ["Extra.txt", "One.md", "Stray.txt"]
        )
        self.assertIn("not tracked", self.out.getvalue())
        self.assertIn("did not write", self.out.getvalue())

    def test_convert_without_jobs_uses_the_config_folder(self):
        tracked = self.drive.add("One.txt", txt("One", A), folder=FID)
        m = mf.Manifest(self.root / "manifest.json", FID)
        m.record(mf.Entry(A, mf.COMPLETED, "One", tracked))
        m.save()
        cfg = config.Config(PLAYLIST, "", FID, "txt", "home", False, True, 60)
        with (
            patch.object(config, "load", return_value=cfg),
            patch.object(convert_to_markdown.time, "sleep"),
        ):
            rc = self.cli(convert_to_markdown, "--apply")
        self.assertEqual(rc, 0)
        self.assertEqual([f["name"] for f in self.drive.live(FID)], ["One.md"])

    def test_batch_tools_check_jobs_first(self):
        from tools import dedupe_all

        jobs = self.root / "jobs.toml"
        jobs.write_text('[[job]]\nfolder_id = "FOLDER0001"\n', encoding="utf-8")
        with (
            patch.object(dedupe_all, "JOBS_PATH", jobs),
            patch.object(dedupe_all.subprocess, "run") as spawn,
        ):
            self.assertNotIn(self.cli(dedupe_all), (0, None))
            self.assertNotIn(self.cli(convert_to_markdown), (0, None))
        spawn.assert_not_called()

    def test_reports_read_configured_manifests_only(self):
        self.manifest([(A, "d1")], name="manifest.json")
        self.manifest([(B, "d2")], name="first.json")
        (self.root / "jobs.toml").write_text(
            '[[job]]\nname = "First"\nfolder_id = "F"\nplaylist_url = "p"\n', encoding="utf-8"
        )
        (self.root / "token-work.json").write_text('{"entries": {"x": {}}}')
        (self.root / "credentials.json").write_text("{}")
        _, rows, _ = audit.build()
        self.assertEqual([r[0] for r in rows], ["manifest", "first"])
        with patch.object(status, "STATE_DIR", self.root):
            self.assertEqual(
                [p.name for p in status.manifest_paths()], ["manifest.json", "first.json"]
            )

    def test_report_warns_about_a_broken_manifest(self):
        (self.root / "bad.json").write_text("{not json")
        with redirect_stdout(io.StringIO()), patch.object(sys, "stderr", io.StringIO()) as err:
            out, rows, _ = audit.build(["bad.json", "missing.json"])
        self.assertEqual(rows, [])
        self.assertIn("bad.json: unreadable", err.getvalue())
        self.assertIn("missing.json: missing", "\n".join(out))


class AuthCheck(Base):
    """Review item 09: say what was checked and what was skipped."""

    def run_check(self, email=""):
        from tools import check_auth

        cfg = config.Config("p", "", "F", "txt", "home", False, True, 60, account_email=email)
        with (
            patch.object(config, "load", return_value=cfg),
            patch.object(check_auth, "drive_service", return_value=self.drive),
            patch.object(check_auth, "docs_service", return_value=self.docs),
            patch.object(sys, "argv", ["check_auth"]),
        ):
            rc = check_auth.main()
        auth._profile = None
        return rc

    def test_skips_are_reported_not_passed(self):
        self.drive.add("One.txt", txt("One", A))
        self.assertEqual(self.run_check(), 0)
        self.assertIn("skipped  Docs API read", self.out.getvalue())
        self.assertIn("2 skipped", self.out.getvalue())
        self.assertEqual(self.drive.creates, 0)

    def test_wrong_account_fails(self):
        self.assertEqual(self.run_check("other@example.com"), 1)


class Demo(unittest.TestCase):
    """The README shows the demo's real output; keep the two in step."""

    def test_readme_matches_demo(self):
        import importlib.util

        root = Path(__file__).resolve().parent.parent
        spec = importlib.util.spec_from_file_location("demo", root / "examples" / "demo.py")
        demo = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(demo)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(demo.main(), 0)
        shown = "\n".join(out.getvalue().strip().splitlines()[2:])
        self.assertIn(shown, (root / "README.md").read_text(encoding="utf-8"))


class Cleaner(unittest.TestCase):
    """Review item 10: remove rolling repetition, keep speech."""

    def text(self, vtt):
        from pipeline import clean

        return clean.vtt_to_text(vtt)[0]

    def test_rolling_fixture(self):
        vtt = (Path(__file__).parent / "data" / "rolling_auto.vtt").read_text(encoding="utf-8")
        self.assertEqual(
            self.text(vtt),
            (
                "so today we're going to talk about how the archive keeps track of videos "
                "and why a title is not enough two interviews can share a title no really two "
                "of them the number we saw was 42 and then we took the train to Rome was late "
                "I said it again I said it again thank you thank you all"
            ),
        )

    def test_manual_captions(self):
        vtt = (
            "WEBVTT\n\nSTYLE\n::cue { color: white }\n\nNOTE written by hand\n\n"
            "1\n00:01.000 --> 00:03.000\n- [Anna] Who's there?\n<i>It's me.</i>\n\n"
            "2\n00:04.000 --> 00:06.000 line:90%\n[applause] Caf\u00e9 &amp; \u201cquotes\u201d\n\n"
            "3\n00:07.000 --> 00:08.000\n7\n\n"
            "intro-cue\n00:20.000 --> 00:21.000\nWho's there?\n"
        )
        self.assertEqual(
            self.text(vtt), "Who's there? It's me. Caf\u00e9 & \u201cquotes\u201d 7 Who's there?"
        )

    def test_repetition_later_in_time_is_kept(self):
        vtt = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nI<00:00:00.500><c> agree.</c>\n\n"
            "00:00:09.000 --> 00:00:10.000\nI agree.\n"
        )
        self.assertEqual(self.text(vtt), "I agree. I agree.")

    def test_one_word_overlap_is_not_merged(self):
        vtt = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nwhat<00:00:00.500><c> I</c> said was that\n\n"
            "00:00:02.000 --> 00:00:04.000\nthat is wrong\n"
        )
        self.assertEqual(self.text(vtt), "what I said was that that is wrong")

    def test_manual_captions_keep_every_cue(self):
        vtt = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nSo is the answer yes or no?\n\n"
            "00:00:02.000 --> 00:00:03.000\nNo.\n\n"
            "00:00:03.000 --> 00:00:05.000\nI said the answer is yes.\n\n"
            "00:00:05.000 --> 00:00:06.000\nThe answer is yes.\n"
        )
        self.assertEqual(
            self.text(vtt),
            "So is the answer yes or no? No. I said the answer is yes. The answer is yes.",
        )

    def test_rolling_captions_are_still_deduplicated(self):
        vtt = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n \nwe<00:00:01.000><c> took</c>\n\n"
            "00:00:02.000 --> 00:00:04.000\nwe took\nthe<00:00:03.000><c> train</c>\n"
        )
        self.assertEqual(self.text(vtt), "we took the train")

    def test_windows_line_endings_and_no_header(self):
        vtt = "00:00:00.000 --> 00:00:01.000\r\nHello.\r\n\r\n00:00:05.000 --> 00:00:06.000\r\nBye.\r\n"
        self.assertEqual(self.text(vtt), "Hello. Bye.")


class Retry(unittest.TestCase):
    """Drive's per-user rate limits arrive as 403 and must be retried."""

    def http(self, status, reason):
        import httplib2
        from googleapiclient.errors import HttpError

        body = {
            "error": {
                "code": status,
                "message": "x",
                "errors": [{"domain": "usageLimits", "reason": reason, "message": "x"}],
            }
        }
        return HttpError(httplib2.Response({"status": status}), json.dumps(body).encode())

    def calls(self, exc):
        from pipeline import resilience

        n = []

        def fail():
            n.append(1)
            raise exc

        with patch.object(resilience.time, "sleep"), redirect_stdout(io.StringIO()):
            try:
                resilience.with_retry(fail)
            except Exception as raised:
                return len(n), raised
        self.fail("no error raised")

    def test_403_rate_limits_are_retried(self):
        from pipeline import resilience

        for reason in ("userRateLimitExceeded", "rateLimitExceeded"):
            with self.subTest(reason):
                n, raised = self.calls(self.http(403, reason))
                self.assertEqual(n, resilience.MAX_ATTEMPTS)
                self.assertIsInstance(raised, resilience.QuotaExhausted)

    def test_403_forbidden_is_not_retried(self):
        from googleapiclient.errors import HttpError

        n, raised = self.calls(self.http(403, "insufficientFilePermissions"))
        self.assertEqual(n, 1)
        self.assertIsInstance(raised, HttpError)


LOCK_HOLDER = """
import sys, time
sys.path.insert(0, {root!r})
from pipeline import lock
from pathlib import Path
lock.LOCK_DIR = Path({lockdir!r})
try:
    with lock.FolderLock("F", sys.argv[1]):
        print("GOT", flush=True)
        time.sleep(float(sys.argv[2]))
except lock.AlreadyRunning:
    print("REFUSED", flush=True)
"""


class Locking(unittest.TestCase):
    """Review item 06, with real separate processes."""

    def setUp(self):
        import subprocess

        self.sp = subprocess
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = str(Path(__file__).resolve().parent.parent)
        self.script = self.tmp / "holder.py"
        self.script.write_text(LOCK_HOLDER.format(root=root, lockdir=str(self.tmp / ".locks")))

    def start(self, label, hold):
        return self.sp.Popen(
            [sys.executable, str(self.script), label, str(hold)], stdout=self.sp.PIPE, text=True
        )

    def test_two_processes_one_winner(self):
        procs = [self.start(f"p{i}", 1.5) for i in range(4)]
        outs = sorted(p.communicate(timeout=30)[0].strip() for p in procs)
        self.assertEqual(outs.count("GOT"), 1, outs)

    def test_crashed_owner_does_not_block(self):
        holder = self.start("crash", 60)
        self.assertEqual(holder.stdout.readline().strip(), "GOT")
        holder.kill()
        holder.wait(timeout=10)
        holder.stdout.close()
        nxt = self.start("next", 0)
        out = nxt.communicate(timeout=30)[0].strip().splitlines()
        self.assertEqual(out[-1], "GOT", out)

    def test_different_folders_do_not_block_each_other(self):
        with patch.object(lock, "LOCK_DIR", self.tmp / ".locks"):
            with lock.FolderLock("F1", "a"), lock.FolderLock("F2", "b"):
                pass

    def test_folder_id_cannot_leave_the_lock_directory(self):
        with patch.object(lock, "LOCK_DIR", self.tmp / ".locks"), self.assertRaises(SystemExit):
            lock.FolderLock("../escaped", "a")
        self.assertFalse((self.tmp / "escaped.lock").exists())


if __name__ == "__main__":
    unittest.main()
