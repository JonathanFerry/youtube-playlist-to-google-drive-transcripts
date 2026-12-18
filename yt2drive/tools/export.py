#!/usr/bin/env python3
"""
export.py - copy transcripts out of Drive to a local folder.

Each file is read the way it is stored: a .txt or .md file is downloaded
as it is, a Google Doc is exported to text/plain (never .docx, whose
zipped XML would only have to be converted back). Markdown files keep
.md; everything else is written as .txt.

Names come from titles. Two videos can share a title, so every title
used by more than one video gets its video ID appended, decided up front
so the names do not depend on the order of the manifest. Titles that
differ only in case count as shared, since macOS and Windows treat such
names as one file.

Resumable: a video whose transcript is already in the folder, under any
name (its header names the same video ID), is skipped. So a later export,
after a second video with the same title has joined, does not write the
first one again under its new name. A local file with the planned name
but a different video, or none, is never overwritten: it is listed as a
conflict. Files are written to a temporary name and renamed into
place, so an interrupted export never leaves a partial file.

    yt2drive export --manifest playlist.json --out ./export
    yt2drive export --manifest playlist.json --out ./export --apply

Exit status:
  0    done
  1    could not start: a bad command line, or the manifest is missing or
       unreadable
  2    a temporary failure: the network, a Drive outage, a rate limit or
       quota that outlasted the retries, or a token refresh that failed
       on the network; one line, try again later
  4    finished, but a file failed or conflicted with one already there
  130  interrupted (Ctrl-C)
"""

from __future__ import annotations

import os
import re
import sys
import time
import unicodedata
from collections import Counter
from pathlib import Path

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.auth import drive_service
from yt2drive.pipeline.drive import MD_MIMES, read_text
from yt2drive.pipeline.exits import EXIT_OK, EXIT_PARTIAL, EXIT_START
from yt2drive.pipeline.manifest import ManifestError, manifest_name, read_data
from yt2drive.pipeline.paths import STATE_DIR
from yt2drive.pipeline.resilience import QuotaExhausted, stops_on_outage, with_retry

# Characters a filesystem will not accept, plus the control range.
ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


# Device names Windows reserves, with or without an extension ("NUL.txt"
# is the null device too). Checked everywhere, so an export copied to
# Windows still opens.
RESERVED = re.compile(r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])(\s*(?:\..*)?)", re.I)


# File names are limited to 255 bytes on most filesystems. The title part
# stays well under that so " [videoId].ext" and the ".part" temp name fit.
MAX_TITLE_CHARS = 150
MAX_TITLE_BYTES = 180


def _truncate_bytes(text: str, limit: int) -> str:
    """text cut to at most limit UTF-8 bytes, on a character boundary."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore").rstrip()


def safe_filename(title: str, video_id: str, shared: bool, ext: str = ".txt") -> str:
    """A filesystem-safe name; titles used by several videos get the ID."""
    name = ILLEGAL.sub("", title).strip().rstrip(".")
    name = re.sub(r"\s+", " ", name)[:MAX_TITLE_CHARS]
    name = _truncate_bytes(name, MAX_TITLE_BYTES) or video_id
    reserved = RESERVED.fullmatch(name)
    if reserved:
        name = reserved.group(1) + "_" + reserved.group(2)
    return f"{name} [{video_id}]{ext}" if shared else f"{name}{ext}"


def plan_names(entries: list[dict]) -> dict[str, str]:
    """video_id -> base filename (no extension), stable across runs."""
    plain = {
        e["video_id"]: safe_filename(e.get("title", ""), e["video_id"], False, "") for e in entries
    }
    uses = Counter(same_file_key(name) for name in plain.values())
    return {
        e["video_id"]: safe_filename(
            e.get("title", ""), e["video_id"], uses[same_file_key(plain[e["video_id"]])] > 1, ""
        )
        for e in entries
    }


def same_file_key(name: str) -> str:
    """name as a case- and normalisation-insensitive filesystem compares it."""
    return unicodedata.normalize("NFC", name).casefold()


def export_one(drive, file_id: str) -> tuple[str, str]:
    """(text, extension) for a stored transcript, read by its real type."""
    meta = with_retry(
        lambda: (
            drive.files().get(fileId=file_id, fields="mimeType", supportsAllDrives=True).execute()
        ),
        label="meta",
    )
    mime = meta.get("mimeType", "")
    # read_text strips the BOM Drive prepends to exports and its CRLFs.
    return read_text(drive, file_id, mime), (".md" if mime in MD_MIMES else ".txt")


def local_video_id(path: Path) -> str:
    """The video ID in a local transcript's header, or "" for any other file."""
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            head = fh.read(4096)  # far more than any header
    except OSError:
        return ""
    return fmt.transcript_header(head).get("Video ID", "")


def exported(out_dir: Path) -> dict[str, Path]:
    """video ID -> the file in out_dir that already holds its transcript."""
    found: dict[str, Path] = {}
    if not out_dir.is_dir():
        return found
    for path in sorted(out_dir.iterdir()):
        if path.suffix in (".txt", ".md") and path.is_file():
            vid = local_video_id(path)
            if vid:
                found.setdefault(vid, path)
    return found


def write_atomically(target: Path, text: str) -> None:
    tmp = target.with_name(f".{target.name}.part")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


@plog.handles_ctrl_c("yt2drive export")
@stops_on_outage("yt2drive export")
def main() -> int:
    ap = args_mod.command_parser("Copy transcripts from Drive to a local folder.", __doc__)
    ap.add_argument("--manifest", type=manifest_name, required=True, help="e.g. playlist.json")
    ap.add_argument("--out", required=True, help="destination directory")
    ap.add_argument("--apply", action="store_true", help="actually write files")
    ap.add_argument("--rate", type=int, default=30, help="exports per minute (default 30)")
    args = ap.parse_args()

    manifest_path = STATE_DIR / args.manifest
    if not manifest_path.exists():
        print(f"missing manifest: {manifest_path}")
        return EXIT_START

    try:
        data = read_data(manifest_path)
    except ManifestError as exc:
        print(exc)
        return EXIT_START
    done = [
        e
        for e in data.get("entries", {}).values()
        if e.get("status") == "completed" and e.get("drive_file_id")
    ]

    out_dir = Path(args.out).expanduser().resolve()
    print(f"{'[APPLY]' if args.apply else '[DRY RUN]'} {args.manifest}")
    print(f"  transcripts : {len(done)}")
    print(f"  destination : {out_dir}\n")

    if not done:
        print("  nothing to export")
        return EXIT_OK

    names = plan_names(done)
    if not args.apply:
        for e in done[:5]:
            print(f"    {names[e['video_id']]}.txt / .md")
        if len(done) > 5:
            print(f"    ... and {len(done) - 5} more")
        print("\nDry run — nothing written. Re-run with --apply.")
        return EXIT_OK

    out_dir.mkdir(parents=True, exist_ok=True)
    drive = drive_service()
    delay = 60.0 / max(args.rate, 1)

    written, skipped, failed = 0, 0, []
    already = exported(out_dir)

    for i, entry in enumerate(done, 1):
        vid = entry["video_id"]
        stem = names[vid]

        # Resume: a file already holding this video's transcript is kept,
        # whatever it is called.
        if vid in already:
            skipped += 1
            continue

        try:
            text, ext = export_one(drive, entry["drive_file_id"])
            target = out_dir / f"{stem}{ext}"
            got = fmt.parse_header(text).get("Video ID", "")
            if got and got != vid:
                raise ValueError(f"Drive file holds video {got}, manifest says {vid}")
            if target.exists():
                raise FileExistsError(
                    f"{target.name} exists and is not this video's transcript; left untouched"
                )
            write_atomically(target, text)
            written += 1
        except QuotaExhausted:
            raise  # exhausted quota or a full Drive: stop, exit 2 (stops_on_outage)
        except Exception as exc:
            # One unexportable document must not end the export; it is
            # listed in the summary.
            failed.append((stem, str(exc)[:90]))

        if i % 100 == 0:
            print(f"  {i}/{len(done)}  written={written} skipped={skipped}", flush=True)
        time.sleep(delay)

    print(f"\n  written : {written}")
    print(f"  skipped : {skipped} (already present)")
    print(f"  failed  : {len(failed)}")
    for name, why in failed[:20]:
        print(f"    - {name[:50]} ({why})")
    if len(failed) > 20:
        print(f"    ... and {len(failed) - 20} more")

    files = [f for f in out_dir.iterdir() if f.suffix in (".txt", ".md")]
    total_bytes = sum(f.stat().st_size for f in files)
    print(f"\n  {len(files):,} files, {total_bytes / 1_048_576:.1f} MB in {out_dir}")
    return EXIT_PARTIAL if failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
