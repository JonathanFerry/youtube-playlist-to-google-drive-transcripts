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

Exit status:
  0    the report was printed or written
  1    a bad command line
  130  interrupted (Ctrl-C)
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import fetch
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.manifest import manifest_name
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
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"{name}: unreadable ({exc})")
            continue
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            problems.append(f"{name}: not a manifest")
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
        entries = json.loads((STATE_DIR / f"{name}.json").read_text(encoding="utf-8")).get(
            "entries", {}
        )
    except (OSError, json.JSONDecodeError):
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
    args = ap.parse_args()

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

    text = "\n".join(out)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"wrote {args.output} ({len(text.splitlines())} lines)")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
