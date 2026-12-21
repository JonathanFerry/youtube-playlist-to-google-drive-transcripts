#!/usr/bin/env python3
"""
refresh.py - make transcripts again with the current text rules, in place.

sync never goes back to a finished video, so a fix to how captions are
chosen or cleaned reaches only new ones. This command fetches the captions
of the finished videos again and, where the text comes out different,
overwrites the same Drive file. The file ID does not change, so links, the
manifest and Drive's revision history carry over. Nothing is deleted and
nothing is duplicated.

The manifest records which rules each transcript was made with
(clean.TEXT_RULES), so an interrupted run carries on where it stopped and
a finished one has nothing left to do.

A file is left as it is, and listed, when:
  - its video is gone, or has no captions any more
  - it is not exactly what this tool writes (a person changed the header,
    or added a note or a paragraph), or it is a Google Doc
  - it was not made from captions
  - the new text looks worse, on a second download too: much shorter than
    the old (less than 80%) unless the old one repeats itself, only the
    first part of the old one, a passage of the old one missing, or all in
    capitals where the old one is not (as some TV captions are)
A word corrected by hand inside the text cannot be told from the original
and is lost; before each file is overwritten, its old text is saved in the
refresh-backup folder beside the manifests.

    yt2drive refresh                              # dry run: how many, per job
    yt2drive refresh --fetch --limit 5            # dry run that compares 5
    yt2drive refresh --apply --job FirstPlaylist
    yt2drive refresh --apply

Before 1.4.5, captions that YouTube sent only in part could be recorded as
finished, with the current rules, so a plain refresh passes them by. With
--short it looks instead at the transcripts, whatever their rules, that
have few words for the length of their video: fewer than 120 a minute, or
the number given. Those cut to half are nearly always among them; a higher
number finds smaller losses and downloads more (--short 1000 is all of
them). The videos' lengths come from the playlist's listing, so videos no
longer in the playlist are not judged, only counted.

    yt2drive refresh --short                      # how many look too short
    yt2drive refresh --short --fetch              # dry run that compares them
    yt2drive refresh --short --apply

Without a jobs.toml, the folder in config.toml and manifest.json are used.

Exit status:
  0    done: every transcript is up to date, or its video is gone
  1    could not start: a bad command line or config, no job by that name,
       a job for another account, or the token belongs to another account
  2    stopped early: YouTube is throttling, the network, a Drive outage, a
       rate limit or quota that outlasted the retries, a full Drive, or
       five downloads in a row that failed; run it again later and it
       carries on
  3    another run holds a job's folder
  4    finished, but some files or jobs need attention (listed at the end)
  5    the manifest could not be saved, so the run stopped
  130  interrupted (Ctrl-C); the next run carries on
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

from yt2drive import sync
from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import auth, fetch
from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.auth import drive_service
from yt2drive.pipeline.clean import TEXT_RULES, in_capitals, vtt_to_text
from yt2drive.pipeline.drive import DOC_MIME, FORMATS, MD_MIMES, download_text, replace_content
from yt2drive.pipeline.exits import (
    EXIT_LOCKED,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_START,
    EXIT_STOPPED,
    EXIT_UNSAVED,
)
from yt2drive.pipeline.lock import AlreadyRunning, FolderLock
from yt2drive.pipeline.manifest import (
    COMPLETED,
    Entry,
    Manifest,
    ManifestError,
    ManifestSaveError,
    manifest_path,
)
from yt2drive.pipeline.paths import STATE_DIR, ensure_dir
from yt2drive.pipeline.resilience import (
    API_ERRORS,
    CircuitBreaker,
    QuotaExhausted,
    is_not_found,
    stops_on_outage,
    with_retry,
)
from yt2drive.tools.convert_to_markdown import load_jobs

BACKUP_DIR = "refresh-backup"
SHORTEST = 0.8  # a new text below this share of the old one's words is not written
PASSAGE = 40  # old words in a row, none of them found in the new text, that count as lost
STRETCH, MISSING = 200, 0.9  # so does this many in a row with this share not found
REPEATED = 1 / 3  # an old text with this share of its phrases said before has lines in it twice
LOOPED = 5  # times running that a phrase of six words or more must repeat to count as stuck
WORDS_A_MINUTE = 120  # people say 150 to 190; under this a transcript may have lost a part
PUNCTUATED = 0.04  # sentence marks per word above which a text counts as punctuated
NOTE = "not refreshed: "  # how the manifest note of a file left as it was begins

CHANGED, SAME, GONE, LOOK = "changed", "same", "gone", "look"


class Stopped(Exception):
    """The run cannot go on now; a later one carries on."""


def outdated(manifest: Manifest) -> list[Entry]:
    """The finished transcripts made with older rules. Those an earlier run
    could not refresh come last, so --limit reaches new ones first."""
    todo = [
        e
        for e in manifest.entries.values()
        if e.status == COMPLETED and e.drive_file_id and e.text_rules < TEXT_RULES
    ]
    return sorted(todo, key=lambda e: e.note.startswith(NOTE))


def too_short(manifest: Manifest, durations: dict[str, float], wpm: int) -> list[Entry]:
    """The finished transcripts with fewer than wpm words for each minute of
    their video, the shortest for their video first."""

    def rate(e: Entry) -> float:
        return e.word_count * 60 / max(durations[e.video_id], 1.0)

    todo = [
        e
        for e in manifest.entries.values()
        if e.status == COMPLETED
        and e.drive_file_id
        and e.source != "asr"
        and e.video_id in durations
        and rate(e) < wpm
    ]
    return sorted(todo, key=rate)


def rebuild(fields: dict, body: str, title: str, markdown: bool) -> str:
    build = fmt.build_markdown if markdown else fmt.build_document
    return build(title, fields["Video ID"], body, fields["Source"])


def current_text(drive, entry: Entry) -> tuple[dict, dict, str, str]:
    """(file, header, body, "") of a transcript, or a reason it must be left."""
    try:
        f = with_retry(
            lambda: (
                drive.files()
                .get(
                    fileId=entry.drive_file_id,
                    fields="id,name,mimeType,trashed",
                    supportsAllDrives=True,
                )
                .execute()
            ),
            label="meta",
        )
    except API_ERRORS as exc:
        if is_not_found(exc):
            return {}, {}, "", "the file is no longer in Drive, or not visible to this account"
        raise
    if f.get("trashed"):
        return f, {}, "", "the file is in the Trash"
    if f["mimeType"] == DOC_MIME:
        return f, {}, "", "Google Docs are not refreshed"
    text = download_text(drive, entry.drive_file_id)
    fields, body = fmt.split_document(text)
    if not fmt.transcript_header(text) or fields["Video ID"] != entry.video_id:
        return f, {}, "", "the header is not this video's"
    if fields.get("Source") != fmt.SOURCE_CAPTIONS:
        return f, {}, "", f"not made from captions (Source: {fields.get('Source', 'missing')})"
    made = rebuild(fields, body, fields["Title"], f["mimeType"] in MD_MIMES)
    if made.strip() != text.strip():
        return f, {}, "", "changed by hand: it is not what this tool writes"
    return f, fields, body, ""


def back_up(job: str, entry: Entry, text: str, markdown: bool) -> Path:
    """Save a transcript's old text. An older copy is kept, never replaced."""
    folder = ensure_dir(STATE_DIR / BACKUP_DIR / job.lower(), private=True)
    ext = ".md" if markdown else ".txt"
    n, path = 1, folder / f"{entry.video_id}{ext}"
    while path.exists():
        if path.read_text(encoding="utf-8") == text:
            return path
        n += 1
        path = folder / f"{entry.video_id}.{n}{ext}"
    path.write_text(text, encoding="utf-8", newline="")
    return path


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", re.sub(r"['\u2019]", "", text.lower()))


def lost_passage(old: str, new: str) -> str:
    """The start of the first passage of old that new does not have, or "".

    Two fetches of one track, or an automatic and a human-written track,
    differ in single words all through; only PASSAGE words in a row with
    no three of them together anywhere in new count. An incomplete
    download ends in such a passage. Everyday phrases turn up elsewhere
    and break up a long one, so a STRETCH of words nearly all missing
    counts as well.
    """
    a, b = _words(old), _words(new)
    known = set(zip(b, b[1:], b[2:], strict=False))
    run = gone = 0
    missing: list[bool] = []
    for i, three in enumerate(zip(a, a[1:], a[2:], strict=False)):
        missing.append(three not in known)
        gone += missing[i] - (missing[i - STRETCH] if i >= STRETCH else 0)
        run = run + 1 if missing[i] else 0
        if run == PASSAGE:
            return " ".join(a[i - PASSAGE + 1 : i - PASSAGE + 9])
        if gone >= STRETCH * MISSING:
            start = max(i - STRETCH + 1, 0)
            return " ".join(a[start : start + 8])
    return ""


def punctuation(text: str) -> float:
    """Sentence marks per word."""
    return len(re.findall(r"[^\W_][.,?!]", text)) / max(len(text.split()), 1)


def loops(text: str) -> str:
    """The first phrase of six to twenty words said LOOPED times running, or "".

    Captions made by speech recognition can get stuck on a sentence.
    """
    ws = _words(text)
    for n in range(6, 21):
        run = 0
        for i in range(len(ws) - n):
            run = run + 1 if ws[i] == ws[i + n] else 0
            if run == n * (LOOPED - 1):
                return " ".join(ws[i + 1 : i + 1 + n])
    return ""


def repeats(text: str) -> float:
    """The share of a text's eight-word phrases that it has already said."""
    ws = _words(text)
    phrases = [tuple(ws[i : i + 8]) for i in range(len(ws) - 7)]
    return 1 - len(set(phrases)) / len(phrases) if phrases else 0.0


def looks_worse(old: str, new: str) -> str:
    """Why new must not replace old, or ""."""
    before, words = len(old.split()), len(new.split())
    # An old text that has its lines several times over should get shorter;
    # what it says is still looked for below.
    if not words or (words < SHORTEST * before and repeats(old) < REPEATED):
        return f"the new text is much shorter: {before} -> {words} words"
    if in_capitals(new) and not in_capitals(old):
        return "the new captions are all in capitals"
    # Captions in capitals, and those that cover part of a video, were typed by
    # a person, so with punctuation. All the words without it are better.
    partial = in_capitals(old) or before < SHORTEST * words
    if not partial and punctuation(old) > PUNCTUATED and punctuation(new) < punctuation(old) / 3:
        return "the new captions have lost the punctuation"
    stuck = loops(new)
    if stuck and not loops(old):
        return f'the new captions repeat "{stuck}" over and over'
    lost = lost_passage(old, new)
    if lost:
        return f'the new text lacks the passage "{lost}..."'
    a, b = _words(old), _words(new)
    if len(b) < len(a) and b[:-1] == a[: len(b) - 1]:  # the last word may be cut too
        return f"the new text is only the first part of the old one: {before} -> {words} words"
    return ""


def refresh_one(
    drive, job: str, entry: Entry, cookies: str, apply: bool, on_throttle=None, pause: float = 0.0
):
    """(outcome, detail, words) for one transcript: changed, same, gone or look."""
    f, fields, body, why = current_text(drive, entry)
    if why:
        return LOOK, why, 0
    for _ in range(2):  # YouTube sometimes sends part of a track; the next try is whole
        try:
            vtt = sync.fetch_captions_with_backoff(entry.video_id, cookies, on_throttle)
        except (fetch.NoCaptions, fetch.Unavailable) as exc:
            return GONE, str(exc), 0
        new = vtt_to_text(vtt)[0]
        why = looks_worse(body, new)
        if not why:
            break
        time.sleep(pause)
    if why:
        return LOOK, why, 0
    words, before = len(new.split()), len(body.split())
    if new == body:
        if apply:
            sync.record_provenance(entry, vtt, new)
        return SAME, f"{words} words", words
    if apply:
        # The download can take minutes; someone may have edited the file.
        if current_text(drive, entry)[1:] != (fields, body, ""):
            return LOOK, "changed in Drive while its captions were being downloaded", 0
        markdown = f["mimeType"] in MD_MIMES
        back_up(job, entry, rebuild(fields, body, fields["Title"], markdown), markdown)
        text = rebuild(fields, new, fields["Title"], markdown)
        replace_content(
            drive, f["id"], text, f["name"], FORMATS["md"][1] if markdown else f["mimeType"]
        )
        sync.record_provenance(entry, vtt, new)
    return CHANGED, f"{before} -> {words} words", words


def run_job(drive, job: dict, cfg, apply: bool, compare: bool, limit: int, short: int = 0) -> dict:
    """Refresh one job's transcripts: the outdated ones or, with short, those
    under that many words a minute. Raises Stopped on a systemic failure."""
    counts = {CHANGED: 0, SAME: 0, GONE: 0, LOOK: 0, "error": 0}
    result: dict = {"counts": counts, "problems": []}
    name = f"{job['name'].lower()}.json"
    try:
        if not manifest_path(name).exists():
            raise ManifestError(f"{name} is missing")
        manifest = Manifest.load_or_new(job["folder_id"], name, "jobs.toml")
    except ManifestError as exc:
        print(f"\n{job['name']}: SKIPPED — {exc}", flush=True)
        result["problems"].append((name, "", str(exc).splitlines()[0]))
        return result

    what = "to refresh"
    if short:
        try:
            lengths = fetch.durations(job["playlist_url"], cfg.cookies_from_browser)
        except (fetch.RateLimited, fetch.FetchFailed) as exc:
            raise Stopped(str(exc)) from exc
        except (fetch.Unavailable, fetch.PlaylistIncomplete) as exc:
            print(f"\n{job['name']}: SKIPPED — {exc}", flush=True)
            result["problems"].append((name, "", str(exc).splitlines()[0]))
            return result
        todo = too_short(manifest, lengths, short)
        unknown = sum(
            e.status == COMPLETED and e.video_id not in lengths for e in manifest.entries.values()
        )
        what = f"under {short} words a minute ({unknown} not judged: no length in the playlist)"
    else:
        todo = outdated(manifest)
    total = len(todo)
    todo = todo[:limit] if limit > 0 else todo
    print(
        f"\n{job['name']}: {total} {what}"
        + (f", the first {len(todo)} now" if len(todo) < total else ""),
        flush=True,
    )
    if not apply and not compare:
        return result

    pace = {"delay": 60.0 / max(cfg.rate_limit_per_minute, 1)}

    def on_throttle() -> None:
        # Never sped up again within a run, as in sync.
        pace["delay"] = min(pace["delay"] * 1.5, 60.0)

    breaker = CircuitBreaker()
    throttled = False  # whether the video before this one was refused with a 429
    for i, entry in enumerate(todo, 1):
        began = time.monotonic()
        try:
            outcome, detail, words = refresh_one(
                drive,
                job["name"],
                entry,
                cfg.cookies_from_browser,
                apply,
                on_throttle,
                pace["delay"],
            )
        except QuotaExhausted as exc:
            raise Stopped(str(exc)) from exc
        except fetch.RateLimited as exc:
            # YouTube can refuse one video for hours while it serves the
            # others: only a second one in a row means it is throttling.
            if throttled:
                raise Stopped(str(exc)) from exc
            throttled = True
            outcome, detail, words = "error", "YouTube refused its captions (429)", 0
        except Exception as exc:
            prefix = f"{sync.FETCH_FAILED}: " if isinstance(exc, fetch.FetchFailed) else ""
            outcome, detail, words = "error", f"{prefix}{str(exc)[:160]}", 0
            breaker.record_failure(
                detail, per_video=sync.failure_category(detail) in sync.PER_VIDEO
            )
        else:
            breaker.record_success()
            throttled = False
        counts[outcome] += 1
        print(f"  [{i}/{len(todo)}] {outcome:7} {entry.title[:50]}: {detail}", flush=True)
        if outcome in (LOOK, "error"):
            result["problems"].append((entry.title, entry.drive_file_id, detail))
        if apply:
            if outcome in (CHANGED, SAME):
                entry.text_rules, entry.word_count, entry.note = TEXT_RULES, words, ""
            else:
                entry.note = f"{NOTE}{detail}"
            manifest.save()
        if breaker.tripped:
            raise Stopped(breaker.reason)
        if i < len(todo):
            time.sleep(max(0.0, pace["delay"] - (time.monotonic() - began)))
    return result


@plog.handles_ctrl_c("yt2drive refresh")
@stops_on_outage("yt2drive refresh")
def main() -> int:
    ap = args_mod.command_parser(
        "Make finished transcripts again with the current text rules, in place.", __doc__
    )
    ap.add_argument("--apply", action="store_true", help="overwrite files (default: dry run)")
    ap.add_argument(
        "--fetch", action="store_true", help="in a dry run, download captions and compare"
    )
    ap.add_argument("--job", help="one job name from jobs.toml (default: all)")
    ap.add_argument(
        "--limit", type=config_mod.non_negative_int, default=0, help="first N files per job"
    )
    ap.add_argument(
        "--short",
        type=config_mod.non_negative_int,
        nargs="?",
        const=WORDS_A_MINUTE,
        default=0,
        metavar="WPM",
        help="instead, the transcripts with fewer than WPM words for each minute of "
        f"video ({WORDS_A_MINUTE} if not given): their captions may have come cut short",
    )
    args = ap.parse_args()

    jobs = load_jobs()
    if args.job:
        jobs = [j for j in jobs if j["name"].lower() == args.job.strip().lower()]
        if not jobs:
            print(f"no job named {args.job}")
            return EXIT_START
    cfg = config_mod.load(allow_placeholders=True)
    other = [j["name"] for j in jobs if j.get("account", cfg.account) != cfg.account]
    if other:
        print(
            f"jobs {other} use a different account than config.toml ({cfg.account}); "
            "run them separately"
        )
        return EXIT_START
    if (args.apply or args.fetch or args.short) and not fetch.ytdlp_path():
        print(fetch.YTDLP_MISSING)
        return EXIT_START

    drive = drive_service()
    for job in jobs:
        email = job.get("email")
        refusal = auth.refuse_wrong_account(drive, None, None if email is None else email.strip())
        if refusal:
            print(f"{job['name']}: {refusal}")
            return EXIT_START
    print("[APPLY]" if args.apply else "[DRY RUN]")

    totals: dict[str, int] = {}
    problems = []
    for job in jobs:
        try:
            with FolderLock(job["folder_id"], f"{job['name'].lower()}.json"):
                res = run_job(drive, job, cfg, args.apply, args.fetch, args.limit, args.short)
        except AlreadyRunning as exc:
            print(f"\n{job['name']}: REFUSING — {exc}")
            return EXIT_LOCKED
        except ManifestSaveError as exc:
            print(f"\n{job['name']}: STOPPED — {exc}")
            return EXIT_UNSAVED
        except Stopped as exc:
            print(f"\nSTOPPED EARLY — {exc}\nRun it again later; it carries on from here.")
            return EXIT_STOPPED
        for k, v in res["counts"].items():
            totals[k] = totals.get(k, 0) + v
        problems += [(job["name"], *p) for p in res["problems"]]

    if args.apply or args.fetch:
        print(f"\nTOTAL {totals}")
    if args.apply and totals.get(CHANGED):
        print(f"The old texts are in {STATE_DIR / BACKUP_DIR}")
    if problems:
        print("\nNeeds attention:")
        for job_name, title, fid, detail in problems:
            print(f"  [{job_name}] {title[:60]} ({fid}): {detail}")
    return EXIT_PARTIAL if problems else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
