"""Maintenance tools: export, typography, renames, conversion and reports."""

from __future__ import annotations

import importlib
import io
import json
import sys
import unittest
import unittest.mock
from contextlib import redirect_stdout
from types import SimpleNamespace as NS
from unittest.mock import patch

from tests.fakes import DOC_MIME, FakeHttpError
from tests.support import (
    FID,
    PLAYLIST,
    A,
    B,
    Base,
    C,
    MockedServices,
    txt,
)
from yt2drive import queue as queue_mod
from yt2drive.pipeline import config, resilience
from yt2drive.pipeline import drive as drive_mod
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import manifest as mf
from yt2drive.tools import (
    audit,
    bootstrap,
    convert_to_markdown,
    dedupe,
    dedupe_all,
    export,
    normalize_typography,
    rename_to_titles,
    status,
)

BROKEN_MANIFESTS = {
    "not JSON": "{not json",
    "a list": "[1, 2]",
    "entries a list": '{"folder_id": "F", "entries": [1]}',
    "an entry a number": '{"folder_id": "F", "entries": {"a": 5}}',
    "not UTF-8": b"\xff\xfe{}",
}


class Maintenance(Base):
    """Tools agree on file types; reports read manifests only."""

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

    def test_export_rerun_after_a_same_title_video_joins_writes_each_video_once(self):
        # The manifest rows are all titled "Interview".
        a = self.drive.add("Interview.txt", txt("Interview", A))
        out = self.root / "out"
        m = self.manifest([(A, a)])
        self.assertEqual(self.cli(export, "--manifest", m, "--out", out, "--apply"), 0)
        self.assertEqual([p.name for p in out.iterdir()], ["Interview.txt"])
        b = self.drive.add("Interview.txt", txt("Interview", B))
        m = self.manifest([(A, a), (B, b)])
        self.assertEqual(self.cli(export, "--manifest", m, "--out", out, "--apply"), 0)
        # A keeps the file it was first written to; B gets its ID.
        self.assertEqual(
            sorted(p.name for p in out.iterdir()), [f"Interview [{B}].txt", "Interview.txt"]
        )
        self.assertIn("skipped : 1 (already present)", self.out.getvalue())

    def test_export_of_a_corrupt_manifest_is_one_line(self):
        m = self.root / "broken.json"
        m.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.cli(export, "--manifest", m, "--out", self.root / "o"), 1)
        self.assertIn("is unreadable", self.out.getvalue())

    def test_export_never_overwrites_another_file(self):
        a = self.drive.add("Interview.txt", txt("Interview", A))
        m = self.manifest([(A, a)])
        out = self.root / "out"
        out.mkdir()
        (out / "Interview.txt").write_text("my own notes", encoding="utf-8")
        self.assertEqual(self.cli(export, "--manifest", m, "--out", out, "--apply"), 4)
        self.assertEqual((out / "Interview.txt").read_text(encoding="utf-8"), "my own notes")
        self.assertEqual([p.name for p in out.iterdir()], ["Interview.txt"])

    def test_export_failure_leaves_no_partial_file(self):
        a = self.drive.add("Interview.txt", txt("Interview", A))
        m = self.manifest([(A, a)])
        out = self.root / "out"
        with patch.object(export.os, "replace", side_effect=OSError("disk full")):
            self.assertEqual(self.cli(export, "--manifest", m, "--out", out, "--apply"), 4)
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

    def test_typography_resolves_inherited_styles(self):
        # A converted Doc carries no explicit styles: 1.15 spacing and
        # Arial 11 come from NORMAL_TEXT and must still be reported.
        d = self.drive.add("Three", txt("Three", C), DOC_MIME)
        self.assertEqual(
            normalize_typography.audit(self.docs, d),
            ["font", "line spacing", "paragraph spacing", "size"],
        )
        cfg = config.Config("p", "", "F", "txt", "home", False, True, 60)
        with patch.object(config, "load", return_value=cfg):
            self.assertEqual(self.cli(normalize_typography, "--apply"), 0)
        self.assertEqual([fid for fid, _ in self.docs.batches], [d])
        self.assertEqual(normalize_typography.audit(self.docs, d), [])
        # A second pass finds nothing left to do.
        with patch.object(config, "load", return_value=cfg):
            self.assertEqual(self.cli(normalize_typography, "--apply"), 0)
        self.assertEqual(len(self.docs.batches), 1)
        self.assertIn("Already compliant : 1", self.out.getvalue())

    def test_typography_compliant_named_style_needs_no_change(self):
        d = self.drive.add("Three", txt("Three", C), DOC_MIME)
        normal = self.docs.named_styles[0]
        normal["paragraphStyle"].update(
            lineSpacing=100, spaceAbove={"unit": "PT"}, spaceBelow={"unit": "PT"}
        )
        normal["textStyle"] = {
            "weightedFontFamily": {"fontFamily": fmt.FONT_FAMILY},
            "fontSize": {"magnitude": fmt.FONT_SIZE_PT, "unit": "PT"},
        }
        self.assertEqual(normalize_typography.audit(self.docs, d), [])
        # A heading style inherits from NORMAL_TEXT but can override it.
        self.docs.named_styles.append(
            {"namedStyleType": "HEADING_1", "textStyle": {"fontSize": {"magnitude": 20}}}
        )
        self.docs.style(d)["paragraph"]["namedStyleType"] = "HEADING_1"
        self.assertEqual(normalize_typography.audit(self.docs, d), ["size"])

    def test_typography_final_newline_checks_explicit_values_only(self):
        normal = normalize_typography.fmt
        doc = {
            "namedStyles": {"styles": [dict(self.docs.named_styles[0])]},
            "body": {
                "content": [
                    {"endIndex": 1, "sectionBreak": {}},
                    {
                        "startIndex": 1,
                        "endIndex": 7,
                        "paragraph": {
                            "paragraphStyle": {
                                "lineSpacing": 100,
                                "spaceAbove": {"unit": "PT"},
                                "spaceBelow": {"unit": "PT"},
                            },
                            "elements": [
                                {
                                    "endIndex": 6,
                                    "textRun": {
                                        "content": "Hello",
                                        "textStyle": {
                                            "weightedFontFamily": {
                                                "fontFamily": normal.FONT_FAMILY
                                            },
                                            "fontSize": {"magnitude": normal.FONT_SIZE_PT},
                                        },
                                    },
                                },
                                {"endIndex": 7, "textRun": {"content": "\n", "textStyle": {}}},
                            ],
                        },
                    },
                ]
            },
        }
        api = unittest.mock.MagicMock()
        api.documents().get().execute.return_value = doc
        self.assertEqual(normalize_typography.audit(api, "d"), [])
        last = doc["body"]["content"][1]["paragraph"]["elements"][1]["textRun"]
        last["textStyle"] = {"weightedFontFamily": {"fontFamily": "Arial"}}
        self.assertEqual(normalize_typography.audit(api, "d"), ["font"])

    def test_rename_keeps_each_files_type(self):
        self.drive.add("old one.txt", txt("New One", A))
        self.drive.add("old two", txt("New Two", B), DOC_MIME)
        self.drive.add(
            "old three.md", txt("New Three", C, builder=fmt.build_markdown), "text/markdown"
        )
        with patch.object(rename_to_titles.time, "sleep"):
            self.assertEqual(self.cli(rename_to_titles, "--folder-id", "F", "--apply"), 0)
        self.assertEqual(
            sorted(f["name"] for f in self.drive.live()),
            ["Markdown: New Three", "New One.txt", "New Two"],
        )

    def test_rename_leaves_files_without_a_transcript_header_alone(self):
        notes = "Agenda for Thursday\nTitle: Budget review\nOwner: me\n"
        self.drive.add("Q3 planning notes.txt", notes)
        self.drive.add("Header only.txt", "Title: Something\nVideo ID: " + A + "\n")
        self.drive.add("Bad id.txt", txt("Real looking", A).replace(A, "not-an-id"))
        self.drive.add("old one.txt", txt("New One", B))
        with patch.object(rename_to_titles.time, "sleep"):
            self.assertEqual(self.cli(rename_to_titles, "--folder-id", "F", "--apply"), 0)
        self.assertEqual(
            sorted(f["name"] for f in self.drive.live()),
            ["Bad id.txt", "Header only.txt", "New One.txt", "Q3 planning notes.txt"],
        )
        self.assertIn("not a transcript", self.out.getvalue())

    def test_write_tools_refuse_the_wrong_account(self):
        # The fake Drive is signed in as tester@example.com.
        (self.root / "config.toml").write_text(
            '[auth]\naccount = "home"\nemail = "a@example.com"\n', encoding="utf-8"
        )
        self.drive.add("old one.txt", txt("New One", A))
        doc = self.drive.add("Two", txt("Two", B), DOC_MIME)
        cfg = config.Config(PLAYLIST, "", "F", "txt", "home", False, True, 60)
        names = sorted(f["name"] for f in self.drive.live())
        with (
            patch.object(config, "load", return_value=cfg),
            patch.object(rename_to_titles.time, "sleep"),
        ):
            for mod, args in (
                (rename_to_titles, ["--folder-id", "F", "--apply"]),
                (normalize_typography, ["--apply"]),
                (convert_to_markdown, ["--apply"]),
            ):
                with self.subTest(mod.__name__):
                    self.assertEqual(self.cli(mod, *args), 1)  # refused: 1, never 2
                    self.assertIn("expects a@example.com", self.out.getvalue())
            self.assertEqual(sorted(f["name"] for f in self.drive.live()), names)
            self.assertEqual(self.docs.batches, [])
            # The right account, named explicitly, may write.
            self.assertEqual(
                self.cli(
                    rename_to_titles,
                    "--folder-id",
                    "F",
                    "--apply",
                    "--account-email",
                    "Tester@example.com",
                ),
                0,
            )
            self.assertEqual(
                self.cli(normalize_typography, "--apply", "--account-email", "tester@example.com"),
                0,
            )
        self.assertIn("New One.txt", [f["name"] for f in self.drive.live()])
        self.assertEqual([fid for fid, _ in self.docs.batches], [doc])

    def rename_with_listing(self, reverse):
        real = drive_mod.list_docs

        def listing(drive, folder_id, **kw):
            out = real(drive, folder_id, **kw)
            return list(reversed(out)) if reverse else out

        with (
            patch.object(rename_to_titles, "list_docs", listing),
            patch.object(rename_to_titles.time, "sleep"),
        ):
            self.assertEqual(self.cli(rename_to_titles, "--folder-id", "F", "--apply"), 0)
        return sorted(f["name"] for f in self.drive.live())

    def test_shared_titles_are_named_the_same_in_any_listing_order(self):
        self.drive.add("old a.txt", txt("Interview", A))
        self.drive.add("old b.txt", txt("Interview", B))
        expected = sorted(["Interview.txt", f"Interview [{B}].txt"])  # the older file keeps it
        for reverse in (True, False, True):
            with self.subTest(reverse=reverse):
                self.assertEqual(self.rename_with_listing(reverse), expected)
        self.assertIn("to rename       : 0", self.out.getvalue().split("[APPLY]")[-1])

    def test_the_file_that_has_the_plain_name_keeps_it(self):
        self.drive.add("old a.txt", txt("Interview", A))
        self.drive.add("Interview.txt", txt("Interview", B))
        for reverse in (False, True):
            self.assertEqual(
                self.rename_with_listing(reverse), sorted(["Interview.txt", f"Interview [{A}].txt"])
            )
        self.assertEqual(
            self.drive.store["f2"]["name"], "Interview.txt"
        )  # B's file was not renamed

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

    def test_empty_title_line_gets_an_insert_only(self):
        text = "Title: \n"
        docs = unittest.mock.MagicMock()
        docs.documents().get().execute.return_value = {
            "body": {
                "content": [
                    {
                        "startIndex": 1,
                        "endIndex": 1 + len(text),
                        "paragraph": {"elements": [{"textRun": {"content": text}}]},
                    }
                ]
            }
        }
        self.assertTrue(drive_mod.update_title_line(docs, "d1", "", "Named"))
        reqs = docs.documents().batchUpdate.call_args.kwargs["body"]["requests"]
        self.assertEqual(reqs, [{"insertText": {"location": {"index": 8}, "text": "Named"}}])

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
        self.assertEqual(rc, 4)  # two files need a person
        self.assertEqual(
            sorted(f["name"] for f in self.drive.live(FID)),
            ["Extra.txt", "Markdown: One", "Stray.txt"],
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
        self.assertEqual([f["name"] for f in self.drive.live(FID)], ["Markdown: One"])

    def test_convert_stops_at_the_first_write_a_full_drive_refuses(self):
        m = mf.Manifest(self.root / "manifest.json", FID)
        for n in range(5):
            vid = f"v{n:010d}"
            m.record(
                mf.Entry(
                    vid,
                    mf.COMPLETED,
                    f"T{n}",
                    self.drive.add(f"T{n}.txt", txt(f"T{n}", vid), folder=FID),
                )
            )
        m.save()
        cfg = config.Config(PLAYLIST, "", FID, "txt", "home", False, True, 60)
        full = resilience.QuotaExhausted(resilience.STORAGE_FULL)
        with (
            patch.object(config, "load", return_value=cfg),
            patch.object(convert_to_markdown.time, "sleep"),
            patch.object(convert_to_markdown, "replace_content", side_effect=full) as write,
            patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            rc = self.cli(convert_to_markdown, "--apply")
        self.assertEqual((rc, write.call_count), (2, 1))  # 2: try again later
        self.assertIn("storage is full", err.getvalue())
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)

    def test_batch_tools_check_jobs_first(self):

        jobs = self.root / "jobs.toml"
        jobs.write_text('[[job]]\nfolder_id = "FOLDER0001"\n', encoding="utf-8")
        with (
            patch.object(dedupe_all, "JOBS_PATH", jobs),
            patch.object(dedupe_all.subprocess, "run") as spawn,
        ):
            self.assertNotIn(self.cli(dedupe_all), (0, None))
            self.assertNotIn(self.cli(convert_to_markdown), (0, None))
        spawn.assert_not_called()

    def test_jobs_are_read_the_same_way_everywhere(self):
        # Values with stray spaces, which the queue accepts, must reach
        # dedupe and conversion stripped.
        jobs = self.root / "jobs.toml"
        jobs.write_text(
            f'[[job]]\nname = "One"\nfolder_id = " {FID} "\nplaylist_url = " {PLAYLIST}1 "\n'
            'account = " "\nemail = " "\n',
            encoding="utf-8",
        )
        self.manifest([], folder=FID, name="one.json")
        with (
            patch.object(dedupe_all, "JOBS_PATH", jobs),
            patch.object(dedupe_all.subprocess, "run", return_value=NS(returncode=0)) as spawn,
        ):
            self.assertEqual(self.cli(dedupe_all), 0)
        cmd = spawn.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--folder-id") + 1], FID)
        self.assertNotIn("--account", cmd)
        self.assertEqual(cmd[cmd.index("--account-email") + 1], "")
        cfg = config.Config(PLAYLIST, "", FID, "txt", "home", False, True, 60)
        with patch.object(config, "load", return_value=cfg):
            self.assertEqual(self.cli(convert_to_markdown, "--job", "ONE"), 0)
        self.assertIn("One: 0 .txt files", self.out.getvalue())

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

    def write(self, name, text):
        path = self.root / name
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")

    def test_every_manifest_reader_answers_a_broken_one_in_one_line(self):
        cfg = config.Config(PLAYLIST, "", "F", "txt", "home", False, True, 60)
        for label, text in BROKEN_MANIFESTS.items():
            with self.subTest(label):
                self.write("manifest.json", text)
                self.write("one.json", text)
                self.out.seek(0)
                self.out.truncate()
                # convert-to-markdown skips the job and says why.
                with patch.object(config, "load", return_value=cfg):
                    self.assertEqual(self.cli(convert_to_markdown), 4)
                self.assertIn("manifest: SKIPPED — Manifest", self.out.getvalue())
                self.assertIn("is unreadable", self.out.getvalue())
                # export and dedupe stop with one line.
                self.assertEqual(
                    self.cli(export, "--manifest", "manifest.json", "--out", self.root / "o"), 1
                )
                with (
                    patch.object(dedupe, "STATE_DIR", self.root),
                    patch.object(dedupe, "drive_service", return_value=self.drive),
                ):
                    self.assertNotIn(
                        self.cli(dedupe, "--manifest", "manifest.json", "--folder-id", "F"),
                        (0, None),
                    )
                # Reports and status leave it out.
                with redirect_stdout(io.StringIO()), patch.object(sys, "stderr", io.StringIO()):
                    _, rows, _ = audit.build(["manifest.json"])
                self.assertEqual(rows, [])
                self.assertEqual(audit.retained("manifest"), 0)
                with patch.object(status, "STATE_DIR", self.root):
                    self.assertEqual(status.summarise(self.root / "manifest.json"), {})
                with patch.object(queue_mod, "STATE_DIR", self.root):
                    self.assertEqual(queue_mod.manifest_count({"name": "One"}), 0)
                # sync and bootstrap refuse it (exit 6 and 1).
                with self.assertRaises(mf.ManifestError):
                    mf.Manifest.load_or_new("F", "manifest.json")
                self.assertNotIn("Traceback", self.out.getvalue())


class MaintenanceWithMockedDrive(MockedServices):
    """Maintenance tools against a mocked Drive."""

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

    def test_report_includes_default_manifest(self):
        self.prepare()
        _, tables, _ = audit.build()
        self.assertEqual([(n, good) for _, n, good, _ in tables], [(1, 1)])


def test_export_names_fit_the_filesystem(tmp_path):
    for title in ("\U0001f600" * 200, "日本語のタイトル" * 30, "é" * 300):
        name = export.safe_filename(title, A, shared=True, ext=".txt")
        assert len(name.encode("utf-8")) <= 200, title[:5]
        assert name.endswith(f" [{A}].txt")
        export.write_atomically(tmp_path / name, "x")
        assert (tmp_path / name).read_text() == "x"


def test_export_names_of_short_titles_are_unchanged():
    assert export.safe_filename("a" * 300, A, shared=False) == "a" * 150 + ".txt"
    assert export.safe_filename("Talk: part 1?", A, shared=False) == "Talk part 1.txt"


def test_query_literals_are_escaped():
    from yt2drive.pipeline.drive import q_literal

    assert q_literal("FOLDER0001") == "'FOLDER0001'"
    assert q_literal("it's") == "'it\\'s'"
    assert q_literal("a\\b") == "'a\\\\b'"


def test_rename_to_titles_names_files_as_sync_does():
    from yt2drive.tools import rename_to_titles

    for title in ("AC/DC live", "a\\b", "Q&A: why?", "Report.txt", "Notes.md"):
        for file_format, mime in (
            ("txt", "text/plain"),
            ("md", "text/markdown"),
            ("gdoc", DOC_MIME),
        ):
            header = txt(title, A)
            assert rename_to_titles.wanted_name(header, "x", mime) == drive_mod.file_name(
                title, file_format
            ), (title, file_format)
    # A Markdown transcript's header is its front matter.
    md = txt("AC/DC", A, builder=fmt.build_markdown)
    assert rename_to_titles.wanted_name(md, "x", "text/markdown") == "Markdown: AC/DC"
    assert rename_to_titles.wanted_name("Title: AC/DC\nnotes\n", "x.txt") is None
    # With no type known, the current name's extension decides.
    assert rename_to_titles.wanted_name(txt("AC/DC", A), "old.md") == "Markdown: AC/DC"
    assert rename_to_titles.wanted_name(txt("AC/DC", A), "Markdown: old") == "Markdown: AC/DC"
    assert rename_to_titles.wanted_name(txt("AC/DC", A), "old") == "AC/DC.txt"


def test_shared_title_id_goes_before_a_real_extension_only():
    mark = rename_to_titles.with_video_id
    assert mark("Markdown: Vol. 2", A, "text/markdown") == f"Markdown: Vol. 2 [{A}]"
    assert mark("Vol. 2", A, DOC_MIME) == f"Vol. 2 [{A}]"
    assert mark("Vol. 2.txt", A, "text/plain") == f"Vol. 2 [{A}].txt"


def test_export_titles_one_filesystem_treats_as_the_same_name_get_ids():
    entries = [
        {"video_id": A, "title": "ΟΔΟΣ"},
        {"video_id": B, "title": "οδοσ"},  # lower() keeps the final sigma; casefold() does not
        {"video_id": C, "title": "Straße"},
        {"video_id": "d1234567890", "title": "STRASSE"},
        {"video_id": "e1234567890", "title": "Solo"},
    ]
    names = export.plan_names(entries)
    assert names[A] == f"ΟΔΟΣ [{A}]" and names[B] == f"οδοσ [{B}]"
    assert names[C] == f"Straße [{C}]"
    assert names["e1234567890"] == "Solo"


def test_export_avoids_names_windows_reserves():
    for title in ("CON", "nul", "Com1", "LPT9", "aux.notes", "NUL "):
        name = export.safe_filename(title, A, shared=False)
        stem = name.split(".")[0].strip().upper()
        assert stem not in {"CON", "PRN", "AUX", "NUL", "COM1", "LPT9"}, name
    assert export.safe_filename("CON", A, shared=False) == "CON_.txt"
    assert export.safe_filename("aux.notes", A, shared=False) == "aux_.notes.txt"
    # Names that only start with a reserved word are unchanged.
    for title in ("Conference", "Null hypothesis", "COM10", "Console wars"):
        assert export.safe_filename(title, A, shared=False) == f"{title}.txt"


class DriveOutage(Base):
    """A Drive outage or a dropped network is "try again later" (exit 2) in
    every Drive tool, in one line, as in sync; a missing or forbidden folder
    is one line and exit 1; other errors are unchanged."""

    def setUp(self):
        super().setUp()
        tools = (
            bootstrap,
            convert_to_markdown,
            dedupe,
            export,
            normalize_typography,
            rename_to_titles,
        )
        for mod in tools:
            self.enterContext(patch.object(mod, "drive_service", return_value=self.drive))
            if hasattr(mod, "docs_service"):
                self.enterContext(patch.object(mod, "docs_service", return_value=self.docs))
        for mod in (convert_to_markdown, dedupe, export):
            self.enterContext(patch.object(mod, "STATE_DIR", self.root))
        self.enterContext(patch.object(convert_to_markdown, "CONFIG_DIR", self.root))
        cfg = config.Config(PLAYLIST, "", "F", "txt", "home", False, True, 60)
        self.enterContext(patch.object(config, "load", return_value=cfg))
        self.enterContext(patch.object(bootstrap, "playlist_titles", return_value={}))
        self.manifest([(A, self.drive.add("Interview.txt", txt("Interview", A)))], name="m.json")
        self.manifest([], name="manifest.json")
        self.commands = (
            (bootstrap, ["--apply"]),
            (convert_to_markdown, ["--apply"]),
            (dedupe, ["--manifest", "m.json", "--folder-id", "F", "--apply"]),
            (normalize_typography, ["--apply"]),
            (rename_to_titles, ["--folder-id", "F", "--apply"]),
        )

    def run_with(self, mod, args, fault):
        self.drive.faults = {m: [fault for _ in range(50)] for m in ("get", "list")}
        with patch("sys.stderr", new_callable=io.StringIO) as err:
            rc = self.cli(mod, *args)
        self.drive.faults = {}
        return rc, err.getvalue()

    def test_an_outage_or_a_dropped_network_exits_2_in_one_line(self):
        for fault in (FakeHttpError(503, "backend error"), OSError(51, "Network is unreachable")):
            for mod, args in self.commands:
                with self.subTest(mod.__name__, fault=type(fault).__name__):
                    rc, err = self.run_with(mod, args, fault)
                    self.assertEqual(rc, 2)
                    self.assertEqual(len(err.strip().splitlines()), 1, err)
                    self.assertIn("run again later", err)
                    self.assertNotIn("Traceback", err)
        self.assertEqual(self.drive.trashed, [])

    def test_exhausted_quota_inside_a_tools_loop_stops_it_at_once(self):
        # Each tool's per-file loop lists a failed file and goes on, but
        # exhausted quota or a full Drive would refuse every file after
        # it: the tool stops at the first, exit 2 in one line.
        for n, vid in enumerate((B, C, "d1234567890")):
            self.drive.add(f"Wrong {n}.txt", txt(f"Talk {n}", vid))
            self.drive.add("Interview.txt", txt("Interview", A))  # untracked copies
            self.drive.add(f"Doc {n}", txt(f"Doc {n}", vid), DOC_MIME)
        rows = [(v, self.drive.add(f"{v}.txt", txt("T", v))) for v in (B, C, "d1234567890")]
        self.manifest(rows, name="e.json")
        dedupe_args = ["--manifest", "m.json", "--folder-id", "F", "--apply"]
        loops = (
            (rename_to_titles, "read_header", ["--folder-id", "F", "--apply"]),
            (rename_to_titles, "rename", ["--folder-id", "F", "--apply"]),
            (dedupe, "read_text", dedupe_args),
            (dedupe, "still_safe", dedupe_args),
            (normalize_typography, "audit", ["--apply"]),
            (export, "export_one", ["--manifest", "e.json", "--out", self.root / "o", "--apply"]),
            (bootstrap, "read_header", ["--apply"]),
        )
        for exhausted in (
            resilience.QuotaExhausted("rate limited after 5 attempts"),
            resilience.QuotaExhausted(resilience.STORAGE_FULL),
        ):
            for mod, name, args in loops:
                with (
                    self.subTest(mod.__name__, loop=name, why=str(exhausted)[:12]),
                    patch.object(mod, name, side_effect=exhausted) as call,
                    patch("sys.stderr", new_callable=io.StringIO) as err,
                ):
                    rc = self.cli(mod, *args)
                    self.assertEqual((rc, call.call_count), (2, 1))
                    self.assertEqual(len(err.getvalue().strip().splitlines()), 1)
                    self.assertTrue(err.getvalue().strip().endswith(f": stopped: {exhausted}"))
        self.assertEqual(self.drive.trashed, [])

    def test_a_missing_or_forbidden_folder_exits_1_in_one_line(self):
        # A mistyped folder ID (404) or one this account may not use (403)
        # is a set-up problem: one line that names it, exit 1.
        missing = FakeHttpError(404, "File not found: NOSUCHFOLDER99.", "notFound")
        denied = FakeHttpError(
            403, "Insufficient permissions for file NOSUCHFOLDER99", "insufficientPermissions"
        )
        says_missing = "the Drive folder or file NOSUCHFOLDER99 was not found (HTTP 404"
        says_denied = "no permission for the Drive folder or file NOSUCHFOLDER99 (HTTP 403"
        for fault, says in ((missing, says_missing), (denied, says_denied)):
            for mod, args in self.commands:
                with self.subTest(mod.__name__, status=fault.status):
                    rc, err = self.run_with(mod, args, fault)
                    self.assertEqual(rc, 1)
                    self.assertEqual(len(err.strip().splitlines()), 1, err)
                    self.assertIn(says, err)
                    self.assertNotIn("Traceback", err)

    def test_any_other_permanent_error_is_raised_as_before(self):
        bad = FakeHttpError(400, "Invalid Value", "invalid")
        for mod, args in self.commands:
            with self.subTest(mod.__name__), self.assertRaises(FakeHttpError):
                self.run_with(mod, args, bad)

    def test_every_drive_tool_is_covered(self):
        from yt2drive import cli
        from yt2drive.pipeline import resilience

        guard = resilience.stops_on_outage("x")(lambda: 0).__code__
        for name, (module, _) in cli.COMMANDS.items():
            mod = importlib.import_module(module)
            # sync answers an outage itself; check-auth reports every
            # failure in its own table.
            if not hasattr(mod, "drive_service") or name in ("sync", "check-auth"):
                continue
            with self.subTest(name):
                layers, fn = [], mod.main
                while fn is not None:
                    layers.append(fn.__code__)
                    fn = getattr(fn, "__wrapped__", None)
                self.assertIn(guard, layers)
