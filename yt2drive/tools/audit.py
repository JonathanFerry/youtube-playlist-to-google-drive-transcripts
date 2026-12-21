#!/usr/bin/env python3
"""
audit.py - what was captured, what was not, and why.

Reads the manifests and writes a report. Intended to be handed to
whoever asked for the transcripts, so it names every video that did not
make it and says plainly whether anything can be done about it.

Which manifests: the ones named with --manifest, or by default the
default run's manifest.json plus one per job in jobs.toml. Nothing else
in the folder is read, so token and credential files never enter a
report. A named manifest that is missing or unreadable is reported as
such rather than skipped silently.

The distinction that matters is recoverable versus not. A deleted video
is gone; a rate-limited one is a healthy video that YouTube happened to
be throttling. Reporting both as "failed" would be useless.

    yt2drive audit                          # print
    yt2drive audit -o report.md             # write markdown
    yt2drive audit --manifest one.json      # just one manifest
    yt2drive audit --verify                 # also check the files in Drive

--verify reads every transcript the manifests say is in Drive and checks it
against its entry, without changing anything: the file is there, in its
folder and not in the Trash; its header is this tool's, has all five
fields (Title, Video ID, URL, Words, Source) and names the same video; its
URL is a YouTube link to that video; its word count is a whole number and
its words are as many as its header and the manifest say; it is not
empty; and, for a transcript made by 1.4.7 or later, its words
are the ones it was made with (text_sha256; Google Docs are left out of
this one, since styling them may change quotation marks). It also lists
the transcripts in the folder that no entry names. Every discrepancy is
reported, none repaired. It reads one file per transcript, so a folder of
thousands takes minutes; --manifest picks one. It runs as the account in
config.toml, or --account.

Exit status:
  0    the report was printed or written
  1    a bad command line
  130  interrupted (Ctrl-C)
"""

from __future__ import annotations

import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import auth, fetch
from yt2drive.pipeline import drive as drive_mod
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.exits import EXIT_OK
from yt2drive.pipeline.manifest import (
    COMPLETED,
    FORMAT_PENDING,
    NOT_A_MANIFEST,
    ManifestError,
    manifest_name,
    read_data,
)
from yt2drive.pipeline.paths import CONFIG_DIR, STATE_DIR

DEFAULT_MANIFEST = "manifest.json"


def default_manifests() -> list[str]:
    """manifest.json and each jobs.toml job's manifest, in that order."""
    names = [DEFAULT_MANIFEST]
    jobs_path = CONFIG_DIR / "jobs.toml"
    if jobs_path.exists():
        from yt2drive.pipeline.config import read_toml

        for job in read_toml(jobs_path).get("job", []):
            if isinstance(job, dict) and isinstance(job.get("name"), str):
                names.append(f"{job['name'].lower()}.json")
    return names


# The reasons fetch._why records for an "unavailable" video, and whether
# anything can be done about each. Age-restricted videos open with the
# cookies of a signed-in adult account; the others do not.
UNAVAILABLE_REASONS = {
    "private video": False,
    "deleted or removed": False,
    "age-restricted": True,
    "region-blocked": False,
    "members only": False,
}
PLACEHOLDER_TITLE = re.compile(r"\[(private|deleted|unavailable) video\]", re.IGNORECASE)
# str() of a googleapiclient HttpError, which is what sync records.
HTTP_ERROR = re.compile(r"<HttpError (\d{3})\b")
PO_TOKEN = re.compile(r"\bpo[ _]token\b", re.IGNORECASE)
NOT_A_BOT = re.compile(r"\bnot a bot\b", re.IGNORECASE)
STORAGE_QUOTA = re.compile(r"\bstorage ?quota\b", re.IGNORECASE)


def _http_reason(status: int, note: str) -> str:
    if status == 429:
        return "rate limited by Google (HTTP 429)"
    if status >= 500:
        return f"Google server error (HTTP {status})"
    if status == 403 and STORAGE_QUOTA.search(note):
        return "Drive storage full"
    return f"Google API error (HTTP {status})"


def classify(entry: dict) -> tuple[str, bool]:
    """Return (human reason, recoverable).

    Goes by the manifest status first, then by the recorded note's known
    shapes: the reasons fetch records for an unavailable video, the
    "rate limited:" and "caption fetch failed:" prefixes sync writes, and
    the HTTP status of a Google API error.

    The title is checked before the note. YouTube replaces the title of a
    video you cannot see with a literal '[Private video]' or '[Deleted
    video]', which is authoritative. yt-dlp's error text for the same
    video says "Please sign in", suggesting cookies would help, but your
    cookies cannot open a video private to someone else's account.
    """
    status = entry.get("status", "?")
    note = (entry.get("note") or "").strip()
    title = (entry.get("title") or "").strip()

    if status == "completed":
        return "captured", True

    placeholder = PLACEHOLDER_TITLE.fullmatch(title)
    if placeholder:
        kind = placeholder.group(1).lower()
        return ("private video" if kind == "private" else "deleted or removed"), False

    if status == "format_pending":
        return "formatting pending", True
    if status == "no_captions":
        return "no captions on YouTube", False
    if note.lower().startswith("rate limited"):
        return "rate limited by YouTube", True
    if status == "unavailable":
        reason = note if note in UNAVAILABLE_REASONS else fetch._why(note)
        if reason:
            return reason, UNAVAILABLE_REASONS.get(reason, False)
        return f"unavailable: {note[:60]}", False
    if status != "failed":
        return f"{status}: {note[:60]}", False

    http = HTTP_ERROR.search(note)
    if http:
        return _http_reason(int(http.group(1)), note), True
    if note.startswith("caption fetch failed"):
        if PO_TOKEN.search(note):
            return "needs a PO token (YouTube anti-bot)", False
        if NOT_A_BOT.search(note):
            return "sign-in required", True
        why = fetch._why(note)
        if why:
            return why, UNAVAILABLE_REASONS[why]
        return "caption download failed", True
    if note.startswith("document missing from Drive"):
        return "file missing from Drive; queued again", True
    if "files already created for this video" in note:
        return "several files for one video; needs review", True
    return f"error: {note[:60]}", True


def build(selected: list[str] | None = None):
    """Returns (header lines, per-manifest rows, reason totals).

    Each row is (name, videos, captured, misses). Entries no longer in
    the latest playlist listing are counted in the totals; the playlist
    columns are split out in render().
    """
    out = ["# Transcript capture report", "", f"Generated {datetime.now():%Y-%m-%d %H:%M}", ""]
    explicit = bool(selected)
    names = selected or default_manifests()
    grand: Counter[str] = Counter()
    per_playlist = []
    problems = []

    for name in dict.fromkeys(names):
        path = STATE_DIR / name
        if not path.exists():
            if explicit:
                problems.append(f"{name}: missing")
            continue
        try:
            entries = read_data(path).get("entries", {})
        except ManifestError as exc:
            why = str(exc).split(" is unreadable: ", 1)[-1]
            problems.append(
                f"{name}: {NOT_A_MANIFEST}"
                if why.startswith(NOT_A_MANIFEST)
                else f"{name}: unreadable ({why})"
            )
            continue
        if not entries:
            continue

        reasons: Counter[str] = Counter()
        misses = []
        for vid, e in entries.items():
            reason, recoverable = classify(e)
            reasons[reason] += 1
            grand[reason] += 1
            if reason != "captured":
                misses.append((vid, e.get("title", ""), reason, recoverable))

        per_playlist.append((path.stem, len(entries), reasons["captured"], misses))

    for problem in problems:
        print(f"WARNING: {problem}", file=sys.stderr)
    if problems:
        out += ["> Not included: " + "; ".join(problems), ""]
    return out, per_playlist, grand


def retained(name: str) -> int:
    """Entries not seen in the manifest's latest playlist listing."""
    try:
        entries = read_data(STATE_DIR / f"{name}.json").get("entries", {})
    except ManifestError:
        return 0
    stamps = [e.get("last_seen_in_playlist", "") for e in entries.values()]
    latest = max(stamps, default="")
    return sum(1 for s in stamps if latest and s != latest)


def render(selected: list[str] | None = None):
    out, per_playlist, grand = build(selected)

    tot_seen = sum(t for _, t, _, _ in per_playlist)
    tot_ok = sum(o for _, _, o, _ in per_playlist)
    pct = 100 * tot_ok / tot_seen if tot_seen else 0

    out += [
        "## Summary",
        "",
        f"**{tot_ok:,} transcripts captured from {tot_seen:,} videos ({pct:.1f}%).**",
        "",
        "| Manifest | Videos | Captured | Rate | No longer in playlist |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, total, ok, _ in per_playlist:
        r = 100 * ok / total if total else 0
        out.append(f"| {name} | {total:,} | {ok:,} | {r:.1f}% | {retained(name):,} |")
    out += [
        f"| **Total** | **{tot_seen:,}** | **{tot_ok:,}** | **{pct:.1f}%** | |",
        "",
        "Videos counts every video a manifest has recorded, including ones "
        "kept after leaving the playlist.",
        "",
    ]

    out += [
        "## Why videos were not captured",
        "",
        "| Reason | Count | Recoverable |",
        "|---|---:|---|",
    ]
    recoverable = {m[2]: m[3] for _, _, _, misses in per_playlist for m in misses}
    for reason, n in grand.most_common():
        if reason == "captured":
            continue
        out.append(f"| {reason} | {n} | {'yes' if recoverable.get(reason) else 'no'} |")
    out.append("")
    return out, per_playlist


def _http_status(exc: Exception) -> int:
    return int(getattr(getattr(exc, "resp", None), "status", 0) or 0)


# The fields of every header this tool writes (format.build_document and
# format.build_markdown), in their order there.
HEADER_FIELDS = ("Title", "Video ID", "URL", "Words", "Source")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}
WHOLE_NUMBER = re.compile(r"[0-9]+")


def youtube_id(url: str) -> str | None:
    """The video ID a YouTube video link points to; None when url is not one.

    Takes the forms YouTube itself links to, over http or https:
    youtube.com/watch?v=ID (also with www. or m.), youtube.com/shorts/ID,
    /embed/ID, /live/ID and youtu.be/ID. A link with a user name, a
    password or a port is not taken.
    """
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname or ""
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.netloc.lower() != host:
        return None
    segments = parts.path.split("/")
    if host == "youtu.be" and len(segments) == 2:
        vid = segments[1]
    elif host in YOUTUBE_HOSTS and parts.path == "/watch":
        ids = parse_qs(parts.query).get("v", [])
        vid = ids[0] if len(ids) == 1 else ""
    elif (
        host in YOUTUBE_HOSTS and len(segments) == 3 and segments[1] in ("shorts", "embed", "live")
    ):
        vid = segments[2]
    else:
        return None
    return vid if fmt.VIDEO_ID.fullmatch(vid) else None


def check_file(drive, vid: str, entry: dict, listed: dict | None, folder_id: str) -> list[str]:
    """What is wrong with the Drive file of one completed entry ([] when nothing).

    listed is the file as the folder listing gave it, or None when the
    listing did not have it. Reads only.
    """
    fid = entry.get("drive_file_id", "")
    if listed is None:
        try:
            meta = drive_mod.with_retry(
                lambda: (
                    drive.files()
                    .get(fileId=fid, fields="id,mimeType,trashed,parents", supportsAllDrives=True)
                    .execute()
                ),
                label="meta",
            )
        except Exception as exc:
            if _http_status(exc) == 404:
                return ["missing from Drive (or not visible to this account)"]
            return [f"could not be read: {str(exc)[:80]}"]
        if meta.get("trashed"):
            return ["in Drive's Trash"]
        if folder_id not in meta.get("parents", []):
            return ["moved out of the folder"]
        mime = meta.get("mimeType", "")
        if mime != drive_mod.DOC_MIME and mime not in ("text/plain", *drive_mod.MD_MIMES):
            return [f"not a transcript file ({mime})"]
        listed = meta
    mime = listed.get("mimeType", "")
    try:
        text = drive_mod.read_text(drive, fid, mime)
    except Exception as exc:
        return [f"could not be read: {str(exc)[:80]}"]
    header, body = fmt.split_document(text)
    if not header:
        if not text.strip():
            return ["empty file"]
        return ["no header of this tool's: changed or replaced"]
    out = []
    lacking = [name for name in HEADER_FIELDS if not header.get(name, "").strip()]
    if lacking:
        out.append(f"its header has no {', '.join(lacking)}")
    named = header.get("Video ID", "").strip()
    if named and named != vid:
        out.append(f"its header names another video ({named})")
    url = header.get("URL", "").strip()
    if url:
        linked = youtube_id(url)
        if linked is None:
            out.append(f"its URL is not a YouTube video link ({url[:60]})")
        elif linked != vid:
            out.append(f"its URL is for another video ({linked})")
    words = len(body.split())
    if not words:
        out.append("no transcript text under the header")
    declared = header.get("Words", "").strip()
    if declared and not WHOLE_NUMBER.fullmatch(declared):
        out.append(f"its header word count is not a whole number ({declared[:20]})")
    elif declared and int(declared) != words:
        out.append(f"its header says {int(declared):,} words, it has {words:,}")
    recorded = entry.get("word_count") or 0
    if recorded and recorded != words:
        out.append(f"the manifest says {recorded:,} words, it has {words:,}")
    made = entry.get("text_sha256", "")
    if made and mime != drive_mod.DOC_MIME and fmt.body_checksum(body) != made:
        out.append("its words are not the ones it was made with (changed since)")
    return out


def verify(drive, data: dict, progress=None) -> tuple[int, list[tuple[str, str, str]]]:
    """Check a manifest's transcripts against its Drive folder, reading only.

    Returns (files checked, [(video ID or file ID, title or name, problem)]).
    """
    folder_id = data.get("folder_id", "")
    if not folder_id:
        return 0, [("", "", "the manifest names no Drive folder")]
    listing = {f["id"]: f for f in drive_mod.list_docs(drive, folder_id)}
    done = {
        vid: e
        for vid, e in data.get("entries", {}).items()
        if e.get("status") in (COMPLETED, FORMAT_PENDING) and e.get("drive_file_id")
    }
    problems = []
    by_file: dict[str, list[str]] = {}
    for vid, e in done.items():
        by_file.setdefault(e["drive_file_id"], []).append(vid)
    for fid, vids in by_file.items():
        if len(vids) > 1:
            problems.append((fid, "", f"named by {len(vids)} entries: {', '.join(sorted(vids))}"))
    for i, (vid, e) in enumerate(sorted(done.items()), 1):
        if progress:
            progress(i, len(done))
        for why in check_file(drive, vid, e, listing.get(e["drive_file_id"]), folder_id):
            problems.append((vid, e.get("title", ""), why))
    for fid, f in sorted(listing.items()):
        if fid not in by_file:
            vid = (f.get("appProperties") or {}).get(drive_mod.APP_VIDEO_KEY, "")
            problems.append((vid or fid, f.get("name", ""), "in the folder, but no entry names it"))
    return len(done), problems


def render_verify(drive, names: list[str]) -> list[str]:
    out = ["## Drive check", "", "Read only: nothing in Drive was changed.", ""]
    for name in dict.fromkeys(names):
        path = STATE_DIR / name
        if not path.exists():
            continue
        try:
            data = read_data(path)
        except ManifestError:
            continue  # already reported as not included

        def progress(i, n, name=name):
            if i == 1 or i % 100 == 0 or i == n:
                print(f"  checking {name}: {i}/{n}", file=sys.stderr, flush=True)

        checked, problems = verify(drive, data, progress)
        out += [f"### {path.stem}: {checked:,} transcripts checked, {len(problems)} problems", ""]
        for key, title, why in problems:
            out.append(f"- `{key}` {title[:60]} — {why}")
        out.append("")
    return out


@plog.handles_ctrl_c("yt2drive audit")
def main() -> int:
    ap = args_mod.command_parser("Report what was captured, and why the rest was not.", __doc__)
    ap.add_argument("-o", "--output", default="", help="write the report to this file")
    ap.add_argument(
        "--manifest",
        type=manifest_name,
        action="append",
        default=[],
        help="manifest file to include (repeatable; default: "
        "manifest.json and one per jobs.toml job)",
    )
    ap.add_argument(
        "--full", action="store_true", help="list every uncaptured video, not just a sample"
    )
    ap.add_argument(
        "--verify",
        action="store_true",
        help="also check each transcript in Drive against its entry (reads only)",
    )
    ap.add_argument("--account", help="account profile to read Drive as (with --verify)")
    args = ap.parse_args()
    drive = None
    if args.verify:
        if args.account:
            auth.set_profile(args.account)
        from yt2drive.pipeline.auth import drive_service

        drive = drive_service()

    out, per_playlist = render(args.manifest)

    out += ["## Videos not captured", ""]
    for name, total, _ok, misses in per_playlist:
        if not misses:
            continue
        out += [f"### {name} ({len(misses)} of {total})", ""]
        misses.sort(key=lambda m: (not m[3], m[2]))
        shown = misses if args.full else misses[:40]
        for vid, title, reason, recoverable in shown:
            flag = " **[recoverable]**" if recoverable else ""
            out.append(f"- `{vid}` {title[:70]} — {reason}{flag}")
        if len(misses) > len(shown):
            out.append(f"- _...and {len(misses) - len(shown)} more (use --full to list all)_")
        out.append("")

    if drive is not None:
        out += render_verify(drive, args.manifest or default_manifests())

    text = "\n".join(out)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"wrote {args.output} ({len(text.splitlines())} lines)")
    else:
        print(text)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
