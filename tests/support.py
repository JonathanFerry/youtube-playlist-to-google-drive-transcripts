"""Shared fixtures: in-memory Drive (Base) and MagicMock services (MockedServices)."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from tests.fakes import FakeDocs, FakeDrive
from yt2drive import queue as queue_mod
from yt2drive import sync as run
from yt2drive.pipeline import auth, config, drive, fetch, lock, manifest, resilience
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import manifest as mf
from yt2drive.tools import (
    audit,
    bootstrap,
    dedupe,
    export,
    normalize_typography,
)


@contextmanager
def legacy_locale(encoding: str = "cp1252"):
    """Open text files as Windows does: in a legacy code page unless told.

    Python reads and writes text in the locale's encoding when no encoding
    is given, and on Windows that is the ANSI code page, not UTF-8.
    """
    real = io.text_encoding

    def text_encoding(given, stacklevel=2):
        return real(given, stacklevel + 1) if given is not None else encoding

    with patch("io.text_encoding", text_encoding):
        yield


BASE_CFG = (
    '[auth]\naccount = "home"\nemail = "me@example.com"\n'
    '[source]\nplaylist_url = "https://www.youtube.com/playlist?list=PLbase"\n'
    '[destination]\nfolder_id = "BASEFOLDER"\nfile_format = "md"\n'
    "[behaviour]\nsync_renames = true\n"
)


PLAYLIST = "https://www.youtube.com/playlist?list=PL"


FID = "FOLDER0001"


VTT = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nOne small step.\n"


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
        self.enterContext(patch.object(auth, "BASE_DIR", self.root))
        self.enterContext(patch.object(auth, "_profile", None))
        self.enterContext(patch.object(lock, "LOCK_DIR", self.root / ".locks"))
        # time is one module object, so this also covers drive and run.
        self.enterContext(patch.object(resilience.time, "sleep"))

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


MOCK_CFG = (
    '[auth]\naccount = "home"\n[source]\nplaylist_url = "https://www.youtube.com/playlist?list=PLsample"\n'
    '[destination]\nfolder_id = "FOLDER0000"\n[behaviour]\n'
)


class MockedServices(unittest.TestCase):
    """run, the tools and the APIs wired to MagicMock services."""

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
        self.cfgfile.write_text(MOCK_CFG, encoding="utf-8")
        self.args = NS(manifest=str(self.mc), limit=0, apply=True)
        self.videos = [fetch.Video(A, "Interview")]
        self.files = []
        for mod in (run, bootstrap, dedupe, export, normalize_typography):
            self.enterContext(patch.object(mod, "drive_service", return_value=self.drive))
            if hasattr(mod, "docs_service"):
                self.enterContext(patch.object(mod, "docs_service", return_value=self.docs))
        for mod, names in (
            (queue_mod, ("CONFIG_DIR", "STATE_DIR")),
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


# The real functions, saved before any test patches them.
real_playlist, real_captions = fetch.playlist, fetch.captions
