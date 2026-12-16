"""
run.py - the pipeline.

Append-and-report. New videos are processed; everything already in the
manifest is skipped; videos removed from the playlist keep their
transcripts and are only reported. Nothing is ever deleted, because a
video pulled from YouTube makes its transcript the only surviving copy.

    python run.py            # dry run
    python run.py --apply    # process and upload

Exit status:
  0  every video was handled (a video with no captions, or a private or
     deleted one, is a handled outcome, not a failure)
  1  could not start: configuration, account, folder, or an incomplete
     playlist listing
  2  stopped early: the circuit breaker tripped or quota ran out
  3  another run holds this folder
  4  finished, but some videos failed, still need formatting, or could
     not be renamed; the next run retries them
  5  the manifest could not be saved; the run stopped before uploading
     anything else
"""

from __future__ import annotations

import argparse
import random
import re
import sys
import time
from collections import defaultdict

from pipeline import auth, fetch
from pipeline import config as config_mod
from pipeline import drive as drive_mod
from pipeline import format as fmt
from pipeline.auth import docs_service, drive_service
from pipeline.clean import vtt_to_text
from pipeline.lock import AlreadyRunning, FolderLock
from pipeline.manifest import (
    COMPLETED,
    FAILED,
    FORMAT_PENDING,
    NO_CAPTIONS,
    UNAVAILABLE,
    Entry,
    Manifest,
    ManifestSaveError,
)
from pipeline.resilience import CircuitBreaker, QuotaExhausted

CAPTION_ATTEMPTS = 4
CAPTION_BASE_DELAY = 15.0  # YouTube throttles for longer than an API does
PLACEHOLDER_TITLE = re.compile(r"^\[(Deleted|Private|Unavailable) video\]$")

EXIT_OK, EXIT_START, EXIT_STOPPED, EXIT_LOCKED, EXIT_PARTIAL, EXIT_UNSAVED = 0, 1, 2, 3, 4, 5


def fetch_captions_with_backoff(video_id, cookies_browser, on_throttle=None):
    """Fetch captions, backing off when YouTube throttles.

    Separate from the Google API retry path in resilience.py: yt-dlp
    failures arrive as text on stderr from a subprocess, not as
    HttpError objects, so they bypass that machinery entirely.
    """
    for attempt in range(1, CAPTION_ATTEMPTS + 1):
        try:
            return fetch.captions(video_id, cookies_browser)
        except fetch.RateLimited:
            if on_throttle:
                on_throttle()
            if attempt == CAPTION_ATTEMPTS:
                raise
            delay = CAPTION_BASE_DELAY * (2 ** (attempt - 1))
            delay += random.uniform(0, delay * 0.25)
            print(
                f"        throttled by YouTube, waiting {delay:.0f}s "
                f"(attempt {attempt}/{CAPTION_ATTEMPTS - 1})",
                flush=True,
            )
            time.sleep(delay)


def finish_upload(entry: Entry, is_doc: bool, docs_api, checkpoint=None) -> Entry:
    """Complete an entry whose file exists in Drive.

    A Google Doc still needs its typography. The file ID is saved first
    (status format_pending), so if styling fails, or the run dies here,
    the next run styles this same file instead of uploading another copy.
    """
    if not is_doc:
        entry.status, entry.note = COMPLETED, ""
        return entry
    entry.status, entry.note = FORMAT_PENDING, "formatting pending"
    if checkpoint:
        checkpoint(entry)
    try:
        drive_mod.apply_typography(docs_api, entry.drive_file_id)
    except Exception as exc:
        entry.note = f"formatting pending: {str(exc)[:150]}"
        return entry
    entry.status, entry.note = COMPLETED, ""
    return entry


def process_one(video, cfg, drive, docs_api, dry_run, on_throttle=None, checkpoint=None):
    """Fetch, clean and upload one video. Returns (Entry, stats)."""
    base = Entry(video_id=video.video_id, status=FAILED, title=video.title)

    try:
        vtt = fetch_captions_with_backoff(video.video_id, cfg.cookies_from_browser, on_throttle)
    except fetch.RateLimited as exc:
        # Counts as a failure so the circuit breaker can see a sustained
        # throttle. Retryable on a later run.
        base.status, base.note = FAILED, f"rate limited: {exc}"
        return base, None
    except fetch.NoCaptions as exc:
        base.status, base.note = NO_CAPTIONS, str(exc)
        return base, None
    except fetch.Unavailable as exc:
        base.status, base.note = UNAVAILABLE, str(exc)
        return base, None
    except fetch.FetchFailed as exc:
        # Network, timeout, an unrecognised yt-dlp error: says nothing
        # about the video, so it is a failure the breaker can see.
        base.status, base.note = FAILED, f"caption fetch failed: {exc}"
        return base, None

    body, stats = vtt_to_text(vtt)
    if not body:
        base.status, base.note = NO_CAPTIONS, "caption track produced no text"
        return base, None

    title = fmt.normalize_title(video.title)
    build = fmt.build_markdown if cfg.file_format == "md" else fmt.build_document
    text = build(title, video.video_id, body, fmt.SOURCE_CAPTIONS)

    base.title = title
    base.source, base.word_count = "captions", stats["words"]
    if dry_run:
        base.status = COMPLETED
        return base, stats

    base.drive_file_id = drive_mod.upload_document(
        drive, cfg.folder_id, title, text, file_format=cfg.file_format, video_id=video.video_id
    )
    return finish_upload(base, cfg.file_format == "gdoc", docs_api, checkpoint), stats


def adopt_created_file(video, found: dict, drive, docs_api, checkpoint) -> Entry:
    """Record a file an earlier, interrupted run created for this video."""
    entry = Entry(
        video_id=video.video_id,
        status=FAILED,
        title=fmt.normalize_title(video.title),
        drive_file_id=found["id"],
        source="captions",
    )
    try:
        _, body = fmt.split_document(
            drive_mod.read_text(drive, found["id"], found.get("mimeType", ""))
        )
        entry.word_count = len(body.split())
    except Exception:
        pass  # the count is informational; the file itself is what matters
    print(f"        found the file an earlier run created ({found['id']}); not uploading again")
    return finish_upload(entry, found.get("mimeType") == drive_mod.DOC_MIME, docs_api, checkpoint)


def file_format_of(mime: str) -> str:
    if mime == drive_mod.DOC_MIME:
        return "gdoc"
    if mime in drive_mod.MD_MIMES:
        return "md"
    return "txt"


def main() -> int:
    ap = argparse.ArgumentParser(description="Archive a playlist's English captions to Drive.")
    ap.add_argument("--apply", action="store_true", help="process and upload")
    ap.add_argument("--manifest", default="manifest.json")
    ap.add_argument("--limit", type=int, default=0, help="stop after N new videos")
    # Explicit settings for one run, used by run_queue.py. They override
    # config.toml for this process only; the file is never changed.
    ap.add_argument("--account", help="account profile (token) to act as")
    ap.add_argument("--account-email", help="refuse to write unless signed in as this email")
    ap.add_argument("--playlist-url")
    ap.add_argument("--folder-id")
    ap.add_argument("--file-format", choices=config_mod.FORMATS)
    args = ap.parse_args()

    cfg = config_mod.load(
        account=args.account,
        account_email=(args.account_email or "").lower(),
        playlist_url=args.playlist_url,
        folder_id=args.folder_id,
        file_format=args.file_format,
    )
    auth.set_profile(cfg.account)
    dry = not args.apply

    # One writer per destination folder. Two concurrent runs each write a
    # complete transcript for every video, so the folder ends up holding
    # two copies of everything. A dry run writes nothing and needs no lock.
    if dry:
        return _run(args, cfg, dry)

    try:
        with FolderLock(cfg.folder_id, args.manifest):
            return _run(args, cfg, dry)
    except AlreadyRunning as exc:
        print(f"\nREFUSING TO START\n\n{exc}\n")
        return EXIT_LOCKED


def _run(args, cfg, dry) -> int:
    drive = drive_service()
    docs_api = docs_service()
    manifest = Manifest.load_or_new(cfg.folder_id, args.manifest)

    folder = (
        drive.files()
        .get(fileId=cfg.folder_id, fields="name,capabilities(canAddChildren)")
        .execute()
    )
    folder_name = folder["name"]

    # Check who is signed in and whether they can write here before any
    # write. A profile name is only a label for a token file.
    who = ""
    if cfg.account_email:
        who = auth.signed_in_email(drive)
        if who != cfg.account_email:
            print(
                f"REFUSING: profile '{cfg.account}' is signed in as {who or 'unknown'}, "
                f"but this run expects {cfg.account_email}."
            )
            return EXIT_START
    if not dry and folder.get("capabilities", {}).get("canAddChildren") is False:
        print(f"REFUSING: the signed-in account cannot add files to folder {folder_name!r}.")
        return EXIT_START

    print(f"{'[DRY RUN]' if dry else '[APPLY]'}")
    print(f"  account  : {cfg.account}" + (f" ({who})" if who else ""))
    print(f"  playlist : {cfg.playlist_url}")
    print(f"  folder   : {folder_name}")
    print(f"  format   : {cfg.file_format}")
    print(f"  manifest : {len(manifest.entries)} existing entries\n")

    try:
        videos = fetch.playlist(cfg.playlist_url, cfg.cookies_from_browser)
    except (fetch.Unavailable, fetch.PlaylistIncomplete) as exc:
        # An incomplete listing must not be treated as the playlist: it
        # would report most videos as removed and rename nothing correctly.
        print(f"ERROR: {exc}")
        return EXIT_START

    videos, repeats = fetch.unique(videos)
    print(
        f"Playlist has {len(videos)} videos."
        + (f" ({repeats} repeated entr{'y' if repeats == 1 else 'ies'} skipped)" if repeats else "")
        + "\n"
    )
    playlist_ids = {v.video_id for v in videos}

    # Reconcile against Drive. A manifest entry marked complete whose
    # document has been deleted or trashed would otherwise be skipped
    # forever, leaving a permanent gap. One folder listing is far cheaper
    # than an existence check per entry.
    listing = drive_mod.list_docs(drive, cfg.folder_id)
    live = {f["id"]: f for f in listing}
    tracked_ids = {e.drive_file_id for e in manifest.entries.values() if e.drive_file_id}
    created_for: dict[str, list[dict]] = defaultdict(list)
    for f in listing:
        vid = (f.get("appProperties") or {}).get(drive_mod.APP_VIDEO_KEY)
        if vid and f["id"] not in tracked_ids:
            created_for[vid].append(f)

    missing = [
        e
        for e in manifest.entries.values()
        if e.status in (COMPLETED, FORMAT_PENDING)
        and e.drive_file_id
        and e.drive_file_id not in live
    ]
    if missing:
        print(
            f"{len(missing)} manifest entries point at documents no longer "
            f"in Drive — they will be reprocessed:"
        )
        for e in missing[:10]:
            print(f"  - {e.video_id}  {e.title[:50]}")
        if len(missing) > 10:
            print(f"  ... and {len(missing) - 10} more")
        print()
        for e in missing:
            e.status = FAILED
            e.drive_file_id = ""
            e.note = "document missing from Drive; queued for reprocessing"

    todo = [v for v in videos if not manifest.is_done(v.video_id)]
    if args.limit:
        todo = todo[: args.limit]

    print(f"To process : {len(todo)}")
    print(
        f"Skipping   : {sum(1 for v in videos if manifest.is_done(v.video_id))} already complete\n"
    )

    processed, skipped_nc, unavailable, failed, pending, renamed = [], [], [], [], [], []
    rename_failures = []
    base_delay = 60.0 / max(cfg.rate_limit_per_minute, 1)
    breaker = CircuitBreaker()
    started_at = time.time()
    stopped_early = ""
    unsaved = ""

    def checkpoint(entry: Entry) -> None:
        """Make a just-created file's ID durable before the next step."""
        manifest.record(entry)
        manifest.save()

    # Adaptive pacing. Every throttle slows the whole run, and the pace
    # never speeds back up within a run: if YouTube is rate limiting, the
    # configured rate was too fast for current conditions and returning to
    # it would just trip the limit again.
    throttle_state = {"count": 0, "multiplier": 1.0}

    def on_throttle():
        throttle_state["count"] += 1
        throttle_state["multiplier"] = min(throttle_state["multiplier"] * 1.5, 8.0)
        print(
            f"        pacing: {throttle_state['multiplier']:.1f}x slower "
            f"({throttle_state['count']} throttles this run)",
            flush=True,
        )

    for i, video in enumerate(todo, 1):
        # Progress with an estimate, so a multi-hour run is legible.
        if i > 1:
            elapsed = time.time() - started_at
            per = elapsed / (i - 1)
            remaining = per * (len(todo) - i + 1)
            eta = f"  ~{remaining / 60:.0f} min left"
        else:
            eta = ""
        print(f"[{i}/{len(todo)}] {video.title[:56]}{eta}")

        existing = manifest.get(video.video_id)
        stats = None
        try:
            if (
                not dry
                and existing
                and existing.status == FORMAT_PENDING
                and existing.drive_file_id in live
            ):
                print("        styling the document uploaded earlier")
                entry = finish_upload(existing, True, docs_api)
            elif not dry and len(created_for.get(video.video_id, [])) == 1:
                entry = adopt_created_file(
                    video, created_for[video.video_id][0], drive, docs_api, checkpoint
                )
            elif not dry and len(created_for.get(video.video_id, [])) > 1:
                entry = Entry(
                    video_id=video.video_id,
                    status=FAILED,
                    title=video.title,
                    note=f"{len(created_for[video.video_id])} files already "
                    "created for this video; review the folder",
                )
            else:
                entry, stats = process_one(
                    video, cfg, drive, docs_api, dry, on_throttle, checkpoint
                )
        except QuotaExhausted as exc:
            stopped_early = str(exc)
            print(f"        STOPPING: {exc}")
            break
        except ManifestSaveError as exc:
            unsaved = f"{exc} (while recording {video.video_id})"
            break
        except Exception as exc:
            # Broad on purpose: one unexpected failure must not end a
            # run of several thousand items. The failure is recorded in
            # the manifest and counted by the circuit breaker, so it is
            # visible and bounded rather than silent.
            entry = Entry(
                video_id=video.video_id, status=FAILED, title=video.title, note=str(exc)[:200]
            )

        if entry.status == COMPLETED:
            note = (
                f"{stats['raw_lines']}->{stats['kept_lines']} lines, {stats['words']} words"
                if stats
                else f"{entry.word_count} words"
            )
            print(f"        ok   ({note})")
            processed.append(entry)
            breaker.record_success()
        elif entry.status == NO_CAPTIONS:
            print("        skip (no captions)")
            skipped_nc.append(entry)
            breaker.record_success()  # not a failure; the video simply has none
        elif entry.status == UNAVAILABLE:
            print(f"        skip ({entry.note})")
            unavailable.append(entry)
            breaker.record_success()  # permanent, and not our fault
        elif entry.status == FORMAT_PENDING:
            print(f"        uploaded, {entry.note}")
            pending.append(entry)
            breaker.record_failure(entry.note)
        else:
            print(f"        FAIL ({entry.note})")
            failed.append(entry)
            breaker.record_failure(entry.note)

        manifest.record(entry)
        if not dry:
            try:
                manifest.save()  # incremental: an interrupted run resumes
            except ManifestSaveError as exc:
                unsaved = f"{exc} (after {video.video_id}" + (
                    f", Drive file {entry.drive_file_id})" if entry.drive_file_id else ")"
                )
                break

        if breaker.tripped:
            stopped_early = breaker.reason
            print(f"\n        STOPPING: {breaker.reason}")
            break

        time.sleep(base_delay * throttle_state["multiplier"])

    # Title sync for documents already present. Only when the manifest is
    # being saved, and with each file's own stored type: a config change
    # from txt to gdoc must not make old .txt files look like Docs.
    if cfg.sync_renames and not dry and not unsaved:
        for video in videos:
            e = manifest.get(video.video_id)
            if not e or e.status != COMPLETED or not e.drive_file_id:
                continue
            # A deleted or private video keeps its slot in the playlist
            # under a placeholder title. Syncing to it would erase the one
            # name left on what may be the last copy of the transcript.
            if PLACEHOLDER_TITLE.match(video.title):
                continue
            wanted = fmt.normalize_title(video.title)
            if e.title != wanted and e.drive_file_id in live:
                stored = file_format_of(live[e.drive_file_id].get("mimeType", ""))
                try:
                    drive_mod.rename(drive, e.drive_file_id, wanted, file_format=stored)
                    if stored == "gdoc" and not drive_mod.update_title_line(
                        docs_api, e.drive_file_id, e.title, wanted
                    ):
                        print(
                            f"  renamed {video.video_id}; its header Title line was "
                            "not the expected text, so it was left as it is"
                        )
                    renamed.append((e.title, wanted))
                    e.title = wanted
                except Exception as exc:
                    rename_failures.append(video.video_id)
                    print(f"  rename failed for {video.video_id}: {exc}")

    # Recorded only now, so new entries get their stamp too.
    manifest.mark_seen(sorted(playlist_ids))

    # Videos in the manifest but no longer in the playlist. Reported only —
    # their transcripts may be the last surviving record.
    dropped = [
        e
        for vid, e in manifest.entries.items()
        if vid not in playlist_ids and e.status == COMPLETED
    ]

    print("\n" + "=" * 64)
    print(f"Processed   : {len(processed)}")
    print(f"No captions : {len(skipped_nc)}")
    print(f"Unavailable : {len(unavailable)}")
    print(f"Failed      : {len(failed)}")
    if pending:
        print(f"Formatting pending : {len(pending)}")
    if renamed or rename_failures:
        print(
            f"Renamed     : {len(renamed)}"
            + (f" ({len(rename_failures)} failed)" if rename_failures else "")
        )
    print(f"Kept (no longer in playlist) : {len(dropped)}")

    def show(label, entries, fmt_fn):
        if not entries:
            return
        print(f"\n{label}")
        for e in entries[:25]:
            print(f"  - {fmt_fn(e)}")
        if len(entries) > 25:
            print(f"  ... and {len(entries) - 25} more")

    show(
        "No captions available — not processed, will retry on later runs:",
        skipped_nc,
        lambda e: f"{e.video_id}  {e.title[:55]}",
    )
    show(
        "Unavailable — private, deleted, or restricted:",
        unavailable,
        lambda e: f"{e.video_id}  {e.title[:45]} ({e.note})",
    )
    show("Failed — will retry on the next run:", failed, lambda e: f"{e.video_id}  {e.note[:60]}")
    show(
        "Uploaded, formatting still to apply on the next run:",
        pending,
        lambda e: f"{e.video_id}  {e.drive_file_id}",
    )
    show(
        "In Drive but no longer in the playlist (kept deliberately):",
        dropped,
        lambda e: f"{e.video_id}  {e.title[:55]}",
    )

    if renamed:
        print("\nRenamed:")
        for old, new in renamed[:20]:
            print(f"  - {old[:40]} -> {new[:40]}")

    if dry:
        print("\nDry run — nothing uploaded, manifest not written.")
        print("Re-run with --apply to process.")
    elif not unsaved:
        try:
            manifest.save()
            print(f"\nManifest saved: {len(manifest.entries)} entries")
        except ManifestSaveError as exc:
            unsaved = str(exc)

    if unsaved:
        print("\n" + "!" * 64)
        print("MANIFEST NOT SAVED — RUN STOPPED")
        print(f"  {unsaved}")
        print("  The last saved manifest is unchanged. No further uploads were")
        print("  started. Files created in this run carry their video ID, so the")
        print("  next run finds them instead of uploading again. Fix the disk or")
        print("  permissions problem, then re-run.")
        print("!" * 64)
        return EXIT_UNSAVED

    if stopped_early:
        done = len(processed) + len(skipped_nc) + len(unavailable) + len(failed) + len(pending)
        print("\n" + "!" * 64)
        print("RUN STOPPED EARLY")
        print(f"  {stopped_early}")
        print(f"  Reached {done} of {len(todo)}.")
        print(
            "  The manifest is accurate for what completed. Re-run to "
            "resume from where this stopped."
        )
        print("!" * 64)
        return EXIT_STOPPED

    if failed or pending or rename_failures:
        return EXIT_PARTIAL
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
