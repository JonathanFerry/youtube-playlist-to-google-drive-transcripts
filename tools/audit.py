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

    python -m tools.audit                          # print
    python -m tools.audit -o report.md             # write markdown
    python -m tools.audit --manifest one.json      # just one manifest
"""


from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from pipeline.paths import CONFIG_DIR, STATE_DIR

DEFAULT_MANIFEST = "manifest.json"


def default_manifests() -> list[str]:
    """manifest.json and each jobs.toml job's manifest, in that order."""
    names = [DEFAULT_MANIFEST]
    jobs_path = CONFIG_DIR / "jobs.toml"
    if jobs_path.exists():
        from pipeline.config import read_toml
        for job in read_toml(jobs_path).get("job", []):
            if isinstance(job, dict) and isinstance(job.get("name"), str):
                names.append(f"{job['name'].lower()}.json")
    return names


def classify(entry: dict) -> tuple[str, bool]:
    """Return (human reason, recoverable).

    The title is checked before the note. YouTube replaces the title of a
    video you cannot see with a literal '[Private video]' or '[Deleted
    video]', which is authoritative — whereas yt-dlp's error text for the
    same video says "Please sign in", suggesting cookies would help. They
    do not: cookies for your account cannot open a video private to
    someone else's. Reading the note first reported three dead videos as
    recoverable and sent us chasing them.
    """
    status = entry.get("status", "?")
    note = (entry.get("note") or "").lower()
    title = (entry.get("title") or "").lower()

    if status == "completed":
        return "captured", True

    # Title is authoritative when YouTube has substituted a placeholder.
    if "[private video]" in title:
        return "private video", False
    if "[deleted video]" in title or "[unavailable video]" in title:
        return "deleted or removed", False

    if status == "format_pending":
        return "formatting pending", True
    if status == "no_captions":
        return "no captions on YouTube", False
    if "po token" in note or "po_token" in note:
        return "needs a PO token (YouTube anti-bot)", False
    if "rate limit" in note or "429" in note or "throttl" in note:
        return "rate limited by YouTube", True
    if "private" in note:
        return "private video", False
    if "deleted" in note or "removed" in note or "unavailable" in note:
        return "deleted or removed", False
    if "sign in" in note or "bot" in note:
        return "sign-in required", True
    if "age" in note:
        return "age-restricted", True
    if "live stream" in note:
        return "live stream not available", False
    if status == "failed":
        return f"error: {(entry.get('note') or '')[:60]}", True
    return f"{status}: {(entry.get('note') or '')[:60]}", False


def build(selected: list[str] | None = None):
    """Returns (header lines, per-manifest rows, reason totals).

    Each row is (name, videos, captured, misses). Entries no longer in
    the latest playlist listing are counted in the totals; the playlist
    columns are split out in render().
    """
    out = ["# Transcript capture report",
           "", f"Generated {datetime.now():%Y-%m-%d %H:%M}", ""]
    explicit = bool(selected)
    names = selected or default_manifests()
    grand = Counter()
    per_playlist = []
    problems = []

    for name in dict.fromkeys(names):
        path = STATE_DIR / name
        if not path.exists():
            if explicit:
                problems.append(f"{name}: missing")
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"{name}: unreadable ({exc})")
            continue
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            problems.append(f"{name}: not a manifest")
            continue
        if not entries:
            continue

        reasons = Counter()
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
        entries = json.loads((STATE_DIR / f"{name}.json").read_text()).get("entries", {})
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

    out += ["## Summary", "",
            f"**{tot_ok:,} transcripts captured from {tot_seen:,} videos "
            f"({pct:.1f}%).**", "",
            "| Manifest | Videos | Captured | Rate | No longer in playlist |",
            "|---|---:|---:|---:|---:|"]
    for name, total, ok, _ in per_playlist:
        r = 100 * ok / total if total else 0
        out.append(f"| {name} | {total:,} | {ok:,} | {r:.1f}% | {retained(name):,} |")
    out += [f"| **Total** | **{tot_seen:,}** | **{tot_ok:,}** | **{pct:.1f}%** | |", "",
            "Videos counts every video a manifest has recorded, including ones "
            "kept after leaving the playlist.", ""]

    out += ["## Why videos were not captured", "",
            "| Reason | Count | Recoverable |", "|---|---:|---|"]
    for reason, n in grand.most_common():
        if reason == "captured":
            continue
        rec = "no"
        if reason in ("rate limited by YouTube", "sign-in required", "age-restricted",
                      "formatting pending"):
            rec = "yes"
        elif reason.startswith("error:"):
            rec = "retry"
        out.append(f"| {reason} | {n} | {rec} |")
    out.append("")
    return out, per_playlist


def main() -> int:
    ap = argparse.ArgumentParser(description="Report what was captured and why not.")
    ap.add_argument("-o", "--output", default="")
    ap.add_argument("--manifest", action="append", default=[],
                    help="manifest file to include (repeatable; default: "
                         "manifest.json and one per jobs.toml job)")
    ap.add_argument("--full", action="store_true",
                    help="list every uncaptured video, not just a sample")
    args = ap.parse_args()

    out, per_playlist = render(args.manifest)

    out += ["## Videos not captured", ""]
    for name, total, ok, misses in per_playlist:
        if not misses:
            continue
        out += [f"### {name} ({len(misses)} of {total})", ""]
        misses.sort(key=lambda m: (not m[3], m[2]))
        shown = misses if args.full else misses[:40]
        for vid, title, reason, recoverable in shown:
            flag = " **[recoverable]**" if recoverable else ""
            out.append(f"- `{vid}` {title[:70]} — {reason}{flag}")
        if len(misses) > len(shown):
            out.append(f"- _...and {len(misses) - len(shown)} more "
                       f"(use --full to list all)_")
        out.append("")

    text = "\n".join(out)
    if args.output:
        Path(args.output).write_text(text)
        print(f"wrote {args.output} ({len(text.splitlines())} lines)")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
