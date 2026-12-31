"""Bootstrap adopts only complete, self-consistent transcripts."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS
from unittest.mock import patch

from tests.fakes import DOC_MIME
from tests.support import (
    A,
    B,
    Base,
    C,
    MockedServices,
    txt,
)
from yt2drive import sync as run
from yt2drive.pipeline import config, fetch
from yt2drive.pipeline import format as fmt
from yt2drive.tools import (
    bootstrap,
)


class Bootstrap(Base):
    """Adopt only complete, self-consistent transcripts."""

    def setUp(self):
        super().setUp()
        for name in ("drive_service",):
            self.enterContext(patch.object(bootstrap, name, return_value=self.drive))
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

    def test_transcripts_made_from_sound_are_marked_whatever_the_model(self):
        made = {A: "Whisper large-v3", B: "Cohere Transcribe 2"}
        for vid, model in made.items():
            label = f"{model} (no YouTube captions available)"
            self.drive.add(f"{vid}.txt", txt(vid, vid).replace(fmt.SOURCE_CAPTIONS, label))
        self.drive.add("Three.txt", txt("Three", C))
        self.cli(bootstrap, "--apply")
        got = {vid: e["source"] for vid, e in self.entries().items()}
        self.assertEqual(got, {A: "asr", B: "asr", C: "captions"})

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

    def test_a_manifest_for_another_folder_stops_with_a_message(self):
        self.manifest([(A, "orig")], folder="OTHER", name="manifest.json")
        self.drive.add("One.txt", txt("One", A))
        stop = self.cli(bootstrap, "--apply")
        self.assertIn("Manifest folder mismatch", stop)
        self.assertIn("this run writes to folder : F (from config.toml)", stop)
        self.assertEqual(self.entries()[A]["drive_file_id"], "orig")


class BootstrapWithMockedDrive(MockedServices):
    """Bootstrap against a mocked Drive."""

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


def test_title_lookup_ignores_a_failed_or_malformed_listing():
    listing = f"{A}\tOne\nnot-an-id\tTwo\n{B}\tThree\n"
    with patch.object(
        bootstrap.subprocess, "run", return_value=NS(returncode=0, stdout=listing, stderr="")
    ):
        assert bootstrap.playlist_titles("p") == {"one": A, "three": B}
    with patch.object(
        bootstrap.subprocess,
        "run",
        return_value=NS(returncode=1, stdout=listing, stderr="HTTP Error 429"),
    ):
        assert bootstrap.playlist_titles("p") == {}


def test_title_lookup_reads_utf8():
    listing = f"{A}\tCafé – 日本\n"
    with patch.object(
        bootstrap.subprocess, "run", return_value=NS(returncode=0, stdout=listing, stderr="")
    ) as run:
        assert bootstrap.playlist_titles("p") == {bootstrap.norm_title("Café – 日本"): A}
    cmd, kwargs = run.call_args[0][0], run.call_args[1]
    assert cmd[cmd.index("--encoding") + 1] == "utf-8"
    assert cmd[cmd.index("--print") + 1] == "%(id)s\t%(title|[Unavailable video])s"
    assert kwargs["encoding"] == "utf-8" and kwargs["errors"] == "replace"


class BootstrapSaveFailure(Base):
    def test_a_failed_save_is_a_message_not_a_traceback(self):
        self.drive.add("One.txt", txt("One", A))
        cfg = type("Cfg", (), dict(folder_id="F", playlist_url="p", cookies_from_browser=""))
        with (
            patch.object(bootstrap, "drive_service", return_value=self.drive),
            patch.object(bootstrap.config_mod, "load", return_value=cfg),
            patch.object(bootstrap, "playlist_titles", return_value={}),
            patch.object(
                bootstrap.Manifest, "save", side_effect=bootstrap.ManifestSaveError("disk full")
            ),
        ):
            rc = self.cli(bootstrap, "--apply")
        self.assertEqual(rc, 5)  # as sync: the manifest could not be saved
        self.assertIn("ERROR: disk full", self.out.getvalue())
        self.assertIn("The manifest was not written", self.out.getvalue())
        self.assertFalse((self.root / "manifest.json").exists())
