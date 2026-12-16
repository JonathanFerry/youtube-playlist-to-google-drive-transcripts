"""
demo.py - the archive's guarantees, shown offline in under a second.

Runs the real pipeline (yt2drive.sync) three times against an in-memory Drive
and generated captions. No Google account, no network, no files outside
a temporary folder. Every number printed is read back from the fake
Drive and the manifest, not asserted.

    python examples/demo.py

1. First run. The playlist lists video A twice, and video B has the same
   title as A. Expect two files, one per video, and one repeat skipped.
2. Second run. A has been renamed on YouTube and B has left the
   playlist. Expect A to keep its file, nothing new uploaded, B kept, and
   a cleanup preview that proposes nothing for Trash.
3. Recovery. Video C is added as a Google Doc and styling fails once
   after the upload. Expect the file ID to be saved as "formatting
   pending", and the next run to style that same file: one upload for C.
"""

from __future__ import annotations

import io
import json
import platform
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.fakes import FakeDocs, FakeDrive  # noqa: E402
from yt2drive import sync as run  # noqa: E402
from yt2drive.pipeline import config, fetch, lock, manifest  # noqa: E402
from yt2drive.pipeline import drive as drive_mod
from yt2drive.pipeline import format as fmt  # noqa: E402
from yt2drive.tools import dedupe  # noqa: E402

A, B, C = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"


def captions(video_id, *_):
    """Generated rolling captions, a different sentence per video."""
    words = {
        A: "rivers carve canyons over millions of years",
        B: "a second interview that happens to share the title",
        C: "a third video added later as a google doc",
    }[video_id].split()
    half = len(words) // 2
    first, second = " ".join(words[:half]), " ".join(words[half:])
    # Auto-captions carry inline word timings; that is how they are recognised.
    timed = words[0] + "".join(
        f"<00:00:00.{i}00><c> {w}</c>" for i, w in enumerate(words[1:half], 1)
    )
    return (
        "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n \n" + timed + "\n\n"
        "00:00:02.000 --> 00:00:04.000\n" + first + "\n" + second + "\n"
    )


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ytpt-demo-"))
    drive, docs = FakeDrive(), FakeDocs(FakeDrive())
    docs.drive = drive
    playlist = []
    patches = [
        patch.object(run, "drive_service", return_value=drive),
        patch.object(run, "docs_service", return_value=docs),
        patch.object(dedupe, "drive_service", return_value=drive),
        patch.object(dedupe, "STATE_DIR", tmp),
        patch.object(run.fetch, "playlist", side_effect=lambda *a: list(playlist)),
        patch.object(run.fetch, "captions", side_effect=captions),
        patch.object(run.time, "sleep"),
        patch.object(drive_mod.time, "sleep"),
        patch.object(manifest, "BASE_DIR", tmp),
        patch.object(lock, "LOCK_DIR", tmp / ".locks"),
    ]
    for p in patches:
        p.start()

    def sync(file_format="txt"):
        cfg = config.Config("demo-playlist", "", "F", file_format, "demo", False, True, 600)
        with redirect_stdout(io.StringIO()):
            return run._run(NS(manifest="demo.json", limit=0, apply=True), cfg, False)

    def entries():
        return json.loads((tmp / "demo.json").read_text())["entries"]

    print(f"Python {platform.python_version()}, commit {commit()}\n")

    # 1 ---------------------------------------------------------------
    playlist[:] = [
        fetch.Video(A, "Interview"),
        fetch.Video(A, "Interview"),
        fetch.Video(B, "Interview"),
    ]
    rc = sync()
    files = drive.live()
    print("1. First run: playlist lists A, A, B; A and B are both titled 'Interview'")
    print(f"   exit {rc}; files in Drive: {len(files)}; uploads: {drive.creates}")
    for f in files:
        head, body = fmt.split_document(f["content"])
        print(f'   {f["name"]:15s} Video ID {head["Video ID"]}  "{body[:44]}"')

    # 2 ---------------------------------------------------------------
    a_file = entries()[A]["drive_file_id"]
    playlist[:] = [fetch.Video(A, "Interview (2019)")]
    before = drive.creates
    rc = sync()
    with (
        patch.object(sys, "argv", ["dedupe", "--manifest", "demo.json", "--folder-id", "F"]),
        redirect_stdout(io.StringIO()) as out,
    ):
        dedupe_rc = dedupe.main()
    proposed = next(line for line in out.getvalue().splitlines() if "verified copies" in line)
    print("\n2. Second run: A renamed on YouTube, B removed from the playlist")
    print(
        f"   exit {rc}; new uploads: {drive.creates - before}; "
        f"A's file ID unchanged: {entries()[A]['drive_file_id'] == a_file}; "
        f"A's file now named: {drive.store[a_file]['name']!r}"
    )
    print(
        f"   B still in Drive: {entries()[B]['drive_file_id'] in {f['id'] for f in drive.live()}}; "
        f"cleanup preview (exit {dedupe_rc}): {proposed.strip()}"
    )

    # 3 ---------------------------------------------------------------
    playlist.append(fetch.Video(C, "Added later"))
    docs.fail_style = 1
    before = drive.creates
    rc1 = sync("gdoc")
    pending = entries()[C]
    rc2 = sync("gdoc")
    done = entries()[C]
    print("\n3. Recovery: C uploads as a Google Doc; styling fails once")
    print(f"   run 1 exit {rc1}: status {pending['status']!r}, file {pending['drive_file_id']}")
    print(
        f"   run 2 exit {rc2}: status {done['status']!r}, file {done['drive_file_id']}; "
        f"uploads for C: {drive.creates - before}; styled: "
        f"{[fid for fid, _ in docs.batches]}"
    )

    for p in patches:
        p.stop()
    shutil.rmtree(tmp, ignore_errors=True)
    return 0


def commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


if __name__ == "__main__":
    sys.exit(main())
