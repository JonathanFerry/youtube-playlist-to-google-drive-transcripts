"""Maintenance tools when one file fails: say so, do the rest, and finish on the next run."""

from __future__ import annotations

import io
import json
import subprocess
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from tests import fakes
from tests.fakes import DOC_MIME, FakeHttpError
from tests.support import FID, PLAYLIST, A, B, Base, C, txt
from yt2drive.pipeline import config, lock
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import manifest as mf
from yt2drive.tools import (
    bootstrap,
    convert_to_markdown,
    export,
    normalize_typography,
    rename_to_titles,
)

MD = "text/markdown"


class ToolFixture(Base):
    def setUp(self):
        super().setUp()
        for mod in (
            bootstrap,
            convert_to_markdown,
            export,
            normalize_typography,
            rename_to_titles,
        ):
            self.enterContext(patch.object(mod, "drive_service", return_value=self.drive))
            if hasattr(mod, "docs_service"):
                self.enterContext(patch.object(mod, "docs_service", return_value=self.docs))
        for mod in (export, convert_to_markdown):
            self.enterContext(patch.object(mod, "STATE_DIR", self.root))
        self.enterContext(patch.object(convert_to_markdown, "CONFIG_DIR", self.root))
        cfg = config.Config(PLAYLIST, "", "F", "txt", "home", False, True, 60)
        self.enterContext(patch.object(config, "load", return_value=cfg))
        self.stderr = self.enterContext(patch("sys.stderr", new_callable=io.StringIO))

    def fails_once_for(self, mod, name, bad):
        """Patch mod.name to raise the first time it is called about file bad."""
        real, failed = getattr(mod, name), []

        def call(*args, **kwargs):
            if bad in args and not failed:
                failed.append(1)
                raise RuntimeError("connection lost")
            return real(*args, **kwargs)

        return patch.object(mod, name, side_effect=call)


class Export(ToolFixture):
    def export(self, *args):
        return self.cli(export, "--manifest", "m.json", "--out", self.root / "out", *args)

    def names(self):
        return sorted(p.name for p in (self.root / "out").iterdir())

    def test_a_file_that_holds_another_video_is_not_exported_under_this_name(self):
        good = self.drive.add("One.txt", txt("One", A))
        wrong = self.drive.add("Two.txt", txt("Two", C))
        self.manifest([(A, good), (B, wrong)])
        self.assertEqual(self.export("--apply"), 4)
        self.assertEqual(self.names(), [f"Interview [{A}].txt"])
        self.assertIn(f"Drive file holds video {C}", self.out.getvalue())

    def test_a_failed_download_is_listed_and_fetched_by_the_next_run(self):
        ids = [self.drive.add(f"T{n}.txt", txt("T", v)) for n, v in enumerate((A, B))]
        self.manifest(zip((A, B), ids, strict=True))
        with self.fails_once_for(export, "export_one", ids[0]):
            self.assertEqual(self.export("--apply"), 4)
            self.assertEqual(len(self.names()), 1)
            self.assertEqual(self.export("--apply"), 0)
        self.assertEqual(len(self.names()), 2)

    def test_a_dry_run_writes_nothing_and_says_how_many_more(self):
        self.manifest([(f"v{n:010d}", f"f{n}") for n in range(7)])
        self.assertEqual(self.export(), 0)
        self.assertIn("... and 2 more", self.out.getvalue())
        self.assertFalse((self.root / "out").exists())

    def test_nothing_to_export(self):
        self.assertEqual(self.export("--apply"), 1)  # no manifest
        self.manifest([])
        self.assertEqual(self.export("--apply"), 0)
        self.assertFalse((self.root / "out").exists())


class Typography(ToolFixture):
    def test_a_doc_that_fails_is_listed_and_only_it_is_styled_next_time(self):
        ids = [self.drive.add(f"Doc {n}", txt(f"Doc {n}", A), DOC_MIME) for n in range(3)]
        self.docs.fail_style = 1
        self.assertEqual(self.cli(normalize_typography, "--apply"), 4)
        self.assertEqual([fid for fid, _ in self.docs.batches], ids[1:])
        self.assertIn("styling rejected", self.out.getvalue())
        self.assertEqual(self.cli(normalize_typography, "--apply"), 0)
        self.assertEqual([fid for fid, _ in self.docs.batches], [*ids[1:], ids[0]])

    def test_a_dry_run_styles_nothing(self):
        self.drive.add("Doc", txt("Doc", A), DOC_MIME)
        self.assertEqual(self.cli(normalize_typography, "--account", "home"), 0)
        self.assertEqual(self.docs.batches, [])
        self.assertIn("Would reformat       : 1", self.out.getvalue())


class Rename(ToolFixture):
    ARGS = ("--folder-id", "F")

    def names(self):
        return sorted(f["name"] for f in self.drive.live())

    def test_a_failed_rename_exits_4_and_the_next_run_does_only_that_one(self):
        ids = [self.drive.add(f"old {n}.txt", txt(f"New {n}", v)) for n, v in enumerate((A, B))]
        with self.fails_once_for(rename_to_titles, "rename", ids[0]):
            self.assertEqual(self.cli(rename_to_titles, *self.ARGS, "--apply"), 4)
            self.assertEqual(self.names(), ["New 1.txt", "old 0.txt"])
            self.assertEqual(self.cli(rename_to_titles, *self.ARGS, "--apply"), 0)
        self.assertEqual(self.names(), ["New 0.txt", "New 1.txt"])
        self.assertEqual(self.cli(rename_to_titles, *self.ARGS, "--apply"), 0)
        self.assertIn("nothing to do", self.out.getvalue())

    def test_a_file_that_cannot_be_read_keeps_its_name(self):
        bad = self.drive.add("old.txt", txt("New", A))
        with self.fails_once_for(rename_to_titles, "read_header", bad):
            self.assertEqual(self.cli(rename_to_titles, *self.ARGS, "--apply"), 0)
        self.assertEqual(self.names(), ["old.txt"])
        self.assertIn("old.txt (connection lost)", self.out.getvalue())

    def test_a_read_only_folder_is_refused_before_any_rename(self):
        self.drive.add("old.txt", txt("New", A))
        real = fakes._Files._meta

        def read_only(files, fid):
            return {**real(files, fid), "capabilities": {"canEdit": False}}

        with patch.object(fakes._Files, "_meta", read_only):
            self.assertEqual(self.cli(rename_to_titles, *self.ARGS, "--apply"), 1)
        self.assertEqual(self.names(), ["old.txt"])
        self.assertIn("cannot modify that folder", self.out.getvalue())

    def test_a_preview_renames_nothing(self):
        for n in range(3):
            self.drive.add(f"old {n}.txt", txt(f"New {n}", A))
        self.assertEqual(self.cli(rename_to_titles, *self.ARGS, "--show", "1"), 0)
        self.assertEqual(self.names(), ["old 0.txt", "old 1.txt", "old 2.txt"])
        self.assertIn("... and 2 more", self.out.getvalue())


class Convert(ToolFixture):
    JOB = '[[job]]\nname = "{0}"\nfolder_id = "{1}"\nplaylist_url = "{2}"\n'

    def setUp(self):
        super().setUp()
        self.jobs_file = self.root / "jobs.toml"

    def jobs(self, *names, extra=""):
        self.jobs_file.write_text(
            "".join(self.JOB.format(n, f"{FID}{i}", PLAYLIST) + extra for i, n in enumerate(names)),
            encoding="utf-8",
        )

    def tracked(self, *docs, name="one.json", folder=f"{FID}0"):
        ids = [self.drive.add(f"T{n}.txt", d, folder=folder) for n, d in enumerate(docs)]
        self.manifest(zip((A, B, C), ids, strict=False), folder=folder, name=name)
        return ids

    def mimes(self, ids):
        return [self.drive.store[i]["mimeType"] for i in ids]

    def test_a_failed_write_is_retried_by_the_next_run_only(self):
        self.jobs("One")
        ids = self.tracked(txt("T0", A), txt("T1", B))
        with self.fails_once_for(convert_to_markdown, "replace_content", ids[0]):
            self.assertEqual(self.cli(convert_to_markdown, "--apply"), 4)
            self.assertEqual(self.mimes(ids), ["text/plain", MD])
            self.assertEqual(self.cli(convert_to_markdown, "--apply"), 0)
        self.assertEqual(self.mimes(ids), [MD, MD])

    def test_a_file_that_disagrees_with_its_record_is_left_as_it_was(self):
        self.jobs("One")
        wrong_words = txt("T1", B).replace("Words: 2", "Words: 99")
        ids = self.tracked(txt("T0", C), wrong_words, "notes, not a transcript")
        before = [self.drive.store[i]["content"] for i in ids]
        self.assertEqual(self.cli(convert_to_markdown, "--apply"), 4)
        self.assertEqual([self.drive.store[i]["content"] for i in ids], before)
        for why in (f"header video ID {C} != manifest {A}", "99 -> 2", "not recognised"):
            self.assertIn(why, self.out.getvalue())

    def test_a_job_without_a_usable_manifest_is_skipped_and_the_next_one_runs(self):
        self.jobs("One", "Two", "Three")
        (self.root / "one.json").write_text("{cut off", encoding="utf-8")
        stray = self.drive.add("T.txt", txt("T", A), folder=f"{FID}1")  # two.json is missing
        ids = self.tracked(txt("T0", A), name="three.json", folder=f"{FID}2")
        self.assertEqual(self.cli(convert_to_markdown, "--apply"), 4)
        self.assertEqual(self.mimes([stray, *ids]), ["text/plain", MD])

    def test_a_folder_in_use_is_refused(self):
        self.jobs("One")
        ids = self.tracked(txt("T0", A))
        with lock.FolderLock(f"{FID}0", "sync"):
            self.assertEqual(self.cli(convert_to_markdown, "--apply"), 3)
        self.assertEqual(self.mimes(ids), ["text/plain"])

    def test_one_job_and_a_limit_can_be_chosen(self):
        self.jobs("One", "Two")
        ids = self.tracked(txt("T0", A), txt("T1", B))
        self.assertEqual(self.cli(convert_to_markdown, "--job", "none"), 1)
        self.assertEqual(self.cli(convert_to_markdown, "--job", "ONE", "--limit", "1"), 0)
        self.assertEqual(self.mimes(ids), ["text/plain"] * 2)  # a dry run
        self.assertEqual(
            self.cli(convert_to_markdown, "--job", "one", "--limit", "1", "--apply"), 0
        )
        self.assertEqual(self.mimes(ids), [MD, "text/plain"])

    def test_a_job_for_another_account_is_refused(self):
        self.jobs("One", extra='account = "work"\n')
        ids = self.tracked(txt("T0", A))
        self.assertEqual(self.cli(convert_to_markdown, "--apply"), 1)
        self.assertEqual(self.mimes(ids), ["text/plain"])


class BootstrapReport(ToolFixture):
    def entries(self):
        return json.loads((self.root / "manifest.json").read_text())["entries"]

    def test_unreadable_and_duplicate_files_are_listed_and_not_recorded(self):
        first = self.drive.add("One.txt", txt("One", A))
        self.drive.add("One again.txt", txt("One", A))
        bad = self.drive.add("Two.txt", txt("Two", B))
        with self.fails_once_for(bootstrap, "read_header", bad):
            self.assertEqual(self.cli(bootstrap, "--apply"), 0)
        self.assertEqual({v: e["drive_file_id"] for v, e in self.entries().items()}, {A: first})
        out = self.out.getvalue()
        self.assertIn("Two.txt (read error: connection lost)", out)
        self.assertIn(f"{A}: One.txt | One again.txt", out)
        # Readable again: the next run records it, and keeps the first record.
        self.assertEqual(self.cli(bootstrap, "--apply"), 0)
        self.assertEqual(sorted(self.entries()), [A, B])

    def test_a_title_match_is_never_taken_for_a_file_without_text(self):
        header = txt("One", A).split("\n---")[0].replace(A, "short")
        self.drive.add("One.txt", header + "\n" + fmt.DELIMITER + "\n")
        with patch.object(bootstrap, "playlist_titles", return_value={"one": A}):
            self.assertEqual(self.cli(bootstrap, "--apply", "--accept-title-matches"), 0)
        self.assertEqual(self.entries(), {})
        self.assertIn("no unique title match", self.out.getvalue())

    def test_an_empty_folder_makes_an_empty_manifest(self):
        self.assertEqual(self.cli(bootstrap, "--apply"), 0)
        self.assertEqual(self.entries(), {})


def test_a_title_lookup_that_cannot_run_or_is_ambiguous_suggests_nothing(capsys):
    for fault in (FileNotFoundError("yt-dlp"), subprocess.TimeoutExpired("yt-dlp", 300)):
        with patch.object(bootstrap.subprocess, "run", side_effect=fault):
            assert bootstrap.playlist_titles("p") == {}
        assert "playlist lookup unavailable" in capsys.readouterr().out
    listing = NS(returncode=0, stderr="", stdout=f"WARNING: x\n{A}\tSame\n{B}\tsame!\n{C}\tOther\n")
    with patch.object(bootstrap.subprocess, "run", return_value=listing) as call:
        assert bootstrap.playlist_titles("p", "firefox") == {"other": C}
    cmd = call.call_args.args[0]
    assert cmd[cmd.index("--cookies-from-browser") + 1] == "firefox"


@pytest.mark.parametrize("status", [403, 503])
def test_verify_does_not_call_an_unreadable_file_missing(status, monkeypatch):
    from tests.fakes import FakeDrive
    from yt2drive.pipeline import resilience
    from yt2drive.tools import audit

    monkeypatch.setattr(resilience.time, "sleep", lambda _: None)
    d = FakeDrive()
    d.faults["get"] = [FakeHttpError(status, "refused") for _ in range(5)]
    entry = {"drive_file_id": "f1", "status": mf.COMPLETED}
    (why,) = audit.check_file(d, A, entry, None, "F")
    assert why.startswith("could not be read") and "refused" in why
