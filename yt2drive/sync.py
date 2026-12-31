"""
sync.py - the pipeline (yt2drive sync).

Append-and-report. New videos are processed; everything already in the
manifest is skipped; videos removed from the playlist keep their
transcripts and are only reported. Nothing is ever deleted, because a
video pulled from YouTube makes its transcript the only surviving copy.

    yt2drive sync            # dry run: list what is new, fetch nothing
    yt2drive sync --fetch    # dry run that also downloads and cleans captions
    yt2drive sync --apply    # process and upload

Exit status:
  0    every video was handled (a video with no captions, or a private or
       deleted one, is a handled outcome, not a failure)
  1    could not start: a bad command line, configuration, a missing
       yt-dlp, the signed-in account is not the expected one, the saved
       token cannot be read, a Google sign-in is needed and there is no
       terminal to do it in, or Drive refused access for a reason that is
       not temporary
  2    stopped early: the circuit breaker tripped on a systemic failure
       (throttling, the network, Drive), quota or a rate limit
       ran out while uploading or renaming, the Drive account's storage is
       full, or a temporary failure (the network, a timeout, an HTTP 5xx
       or 429, YouTube throttling) while reading the Drive folder,
       checking the account, listing the folder or the playlist, or
       refreshing the Google token; run again later
  3    another run holds this folder or this manifest
  4    finished, but some videos failed, still need formatting, or could
       not be renamed; or the circuit breaker stopped the run on failures
       that each belong to one video (premieres, other yt-dlp errors about
       a video); the next run retries them
  5    the manifest could not be saved; the run stopped before uploading
       anything else
  6    this playlist, folder or manifest cannot be used: the playlist does
       not exist, is private, or could not be listed completely; the Drive
       folder was not found or the account cannot add files to it; or the
       manifest cannot be read or belongs to another folder. Nothing was
       changed. Unlike 1, this says nothing about other playlists, so the
       queue goes on to its next job.
  130  interrupted (Ctrl-C); finished videos are recorded and the next run
       resumes
"""

from __future__ import annotations

import argparse
import random
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import auth, fetch
from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline import drive as drive_mod
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.auth import docs_service, drive_service
from yt2drive.pipeline.clean import TEXT_RULES, vtt_to_text
from yt2drive.pipeline.exits import (
    EXIT_LOCKED,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_START,
    EXIT_STOPPED,
    EXIT_UNSAVED,
    EXIT_UNUSABLE,
)
from yt2drive.pipeline.lock import AlreadyRunning, FolderLock, ManifestLock
from yt2drive.pipeline.manifest import (
    COMPLETED,
    FAILED,
    FORMAT_PENDING,
    NO_CAPTIONS,
    UNAVAILABLE,
    Entry,
    Manifest,
    ManifestError,
    ManifestSaveError,
    manifest_name,
    manifest_path,
)
from yt2drive.pipeline.resilience import (
    API_ERRORS,
    CircuitBreaker,
    QuotaExhausted,
    is_not_found,
    is_temporary,
    with_retry,
)

CAPTION_ATTEMPTS = 4
CAPTION_BASE_DELAY = 15.0  # YouTube throttles for longer than an API does
PLACEHOLDER_TITLE = re.compile(r"^\[(Deleted|Private|Unavailable) video\]$")
RATE_LIMITED = "rate limited"  # how a throttled caption fetch's note begins
FETCH_FAILED = "caption fetch failed"  # how any other failed caption fetch's note begins
SEVERAL_FILES = "files already created for this video"

# Why a video failed, as the circuit breaker sees it. Read from the
# manifest note, so a manifest written by an earlier version is read the
# same way. A per-video category is about that one video and says nothing
# about this run; a systemic one is about this run (YouTube throttling
# it, the network, Drive, the sign-in) and would meet every video after it.
THROTTLED = "throttled by YouTube"
NETWORK = "network or YouTube server error"
DRIVE = "Drive or other error"
PREMIERE = "premiere or live event not started"
VIDEO_ERROR = "yt-dlp error about this video"
DUPLICATES = "several files for this video"
PER_VIDEO = frozenset({PREMIERE, VIDEO_ERROR, DUPLICATES})
# yt-dlp's words for a video that is scheduled but not out yet: "Premieres
# in 3 days", "Premiere will begin shortly", "This live event will begin
# in 2 hours". The wait in the message changes from run to run.
NOT_STARTED = re.compile(
    r"\bpremieres?\b|\blive event\b|\bupcoming\b|\bwill begin\b|scheduled", re.IGNORECASE
)

log = plog.get("run")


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
            log.info(
                f"        throttled by YouTube, waiting {delay:.0f}s "
                f"(attempt {attempt}/{CAPTION_ATTEMPTS - 1})",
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


def record_provenance(entry: Entry, vtt: str, body: str) -> None:
    """Note in the entry which captions its text was made from (see Entry)."""
    entry.caption_lang = getattr(vtt, "lang", "")
    entry.caption_kind = getattr(vtt, "kind", "")
    entry.captions_fetched_at = getattr(vtt, "fetched_at", "")
    entry.captions_sha256 = fmt.raw_checksum(vtt)
    entry.text_sha256 = fmt.body_checksum(body)


def process_one(video, cfg, drive, docs_api, dry_run, on_throttle=None, checkpoint=None):
    """Fetch, clean and upload one video. Returns (Entry, stats)."""
    base = Entry(video_id=video.video_id, status=FAILED, title=video.title)

    try:
        vtt = fetch_captions_with_backoff(video.video_id, cfg.cookies_from_browser, on_throttle)
    except fetch.RateLimited as exc:
        # Counts as a failure so the circuit breaker can see a sustained
        # throttle. Retryable on a later run.
        base.status, base.note = FAILED, f"{RATE_LIMITED}: {exc}"
        return base, None
    except fetch.NoCaptions as exc:
        base.status, base.note = NO_CAPTIONS, str(exc)
        return base, None
    except fetch.Unavailable as exc:
        base.status, base.note = UNAVAILABLE, str(exc)
        return base, None
    except fetch.FetchFailed as exc:
        # Network, timeout, a premiere, an unrecognised yt-dlp error: a
        # failure the breaker sees (failure_category says which kind).
        base.status, base.note = FAILED, f"{FETCH_FAILED}: {exc}"
        return base, None

    body, stats = vtt_to_text(vtt)
    if not body:
        base.status, base.note = NO_CAPTIONS, "caption track produced no text"
        return base, None

    if PLACEHOLDER_TITLE.match(video.title):
        # The video plays, but the listing gave no title for it. A file
        # named "[Unavailable video]" would be wrong; the next run tries again.
        base.status, base.note = FAILED, f"{FETCH_FAILED}: YouTube gave no title for this video"
        return base, None

    title = fmt.normalize_title(video.title)
    build = fmt.build_markdown if cfg.file_format == "md" else fmt.build_document
    text = build(title, video.video_id, body, fmt.SOURCE_CAPTIONS)

    base.title = title
    base.source, base.word_count = "captions", stats["words"]
    base.text_rules = TEXT_RULES
    record_provenance(base, vtt, body)
    if dry_run:
        base.status = COMPLETED
        return base, stats

    base.drive_file_id = drive_mod.upload_document(
        drive, cfg.folder_id, title, text, file_format=cfg.file_format, video_id=video.video_id
    )
    return finish_upload(base, cfg.file_format == "gdoc", docs_api, checkpoint), stats


def adopt_created_file(video, found: dict, drive, docs_api, checkpoint) -> Entry:
    """Record a file an earlier, interrupted run created for this video.

    The entry keeps the title the file was written with, read from its
    header, so a video renamed since then is renamed like any other. When
    the header cannot be read, the title is taken from the file's name:
    the video's current title would hide a rename that the file has not
    had, and the file would keep its old name for good.
    """
    mime = found.get("mimeType", "")
    entry = Entry(
        video_id=video.video_id,
        status=FAILED,
        title=title_from_name(found.get("name", ""), mime),
        drive_file_id=found["id"],
        source="captions",
    )
    try:
        header, body = fmt.split_document(drive_mod.read_text(drive, found["id"], mime))
        entry.word_count = len(body.split())
        entry.title = header.get("Title", "").strip() or entry.title
    except Exception:
        pass  # the file itself is what matters; title and count are best effort
    log.info(f"        found the file an earlier run created ({found['id']}); not uploading again")
    return finish_upload(entry, found.get("mimeType") == drive_mod.DOC_MIME, docs_api, checkpoint)


def title_from_name(name: str, mime: str) -> str:
    """The title a transcript file's name stands for: its name without
    the extension, or without "Markdown: " for a Markdown file.

    Markdown files used to be named TITLE.md, so that form is still read.
    """
    file_format = file_format_of(mime)
    if file_format == "md":
        if name.startswith(drive_mod.MD_PREFIX):
            return name.removeprefix(drive_mod.MD_PREFIX)
        return name.removesuffix(".md")
    ext = drive_mod.FORMATS[file_format][0]
    return name[: -len(ext)] if ext and name.endswith(ext) else name


def file_format_of(mime: str) -> str:
    if mime == drive_mod.DOC_MIME:
        return "gdoc"
    if mime in drive_mod.MD_MIMES:
        return "md"
    return "txt"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = args_mod.command_parser("Archive a playlist's English captions to Drive.", __doc__)
    ap.add_argument("--apply", action="store_true", help="process and upload")
    ap.add_argument(
        "--fetch",
        action="store_true",
        help="dry run only: also download and clean each new video's captions (slow)",
    )
    ap.add_argument(
        "--manifest",
        type=manifest_name,
        default="manifest.json",
        help="the manifest's file name in the state directory, one per Drive folder "
        "(default: manifest.json)",
    )
    ap.add_argument(
        "--limit",
        type=config_mod.non_negative_int,
        default=0,
        help="process at most N videos (0: no limit). Every run takes new videos "
        "first, then failed ones, then ones already found to have no captions or "
        "to be unavailable",
    )
    # Explicit settings for one run, used by the queue. They override
    # config.toml for this process only; the file is never changed.
    ap.add_argument("--account", help="account profile (token) to act as")
    ap.add_argument(
        "--account-email",
        help="refuse to write unless signed in as this email (empty: no check)",
    )
    ap.add_argument("--playlist-url")
    ap.add_argument("--folder-id")
    ap.add_argument("--file-format", choices=config_mod.FORMATS)
    plog.add_arguments(ap)
    return ap.parse_args(argv)


def load_config(args: argparse.Namespace, path=None) -> config_mod.Config:
    """config.toml with this run's explicit settings applied."""
    email = args.account_email
    return config_mod.load(
        *([path] if path else []),
        account=args.account,
        account_email=None if email is None else email.strip().lower(),
        playlist_url=args.playlist_url,
        folder_id=args.folder_id,
        file_format=args.file_format,
    )


def main() -> int:
    try:
        return _main()
    except KeyboardInterrupt:
        # The folder lock was released as the stack unwound, and the
        # manifest was saved after each finished video.
        return plog.interrupted(
            "yt2drive sync", "Finished videos are recorded; the next run resumes from here."
        )


def _main() -> int:
    args = parse_args()
    plog.configure(args.verbose, args.quiet)

    cfg = load_config(args)
    auth.set_profile(cfg.account)
    dry = not args.apply

    # One writer per destination folder. Two concurrent runs each write a
    # complete transcript for every video, so the folder ends up holding
    # two copies of everything. A dry run writes nothing and needs no lock.
    if dry:
        return _run(args, cfg, dry)

    try:
        with (
            FolderLock(cfg.folder_id, args.manifest),
            ManifestLock(manifest_path(args.manifest), cfg.folder_id, args.manifest),
        ):
            return _run(args, cfg, dry)
    except AlreadyRunning as exc:
        log.error(f"\nREFUSING TO START\n\n{exc}\n")
        return EXIT_LOCKED


@dataclass
class RunResult:
    """What one sync run did. exit_code is the process exit status."""

    exit_code: int = EXIT_OK
    todo: int = 0
    processed: list[Entry] = field(default_factory=list)
    no_captions: list[Entry] = field(default_factory=list)
    unavailable: list[Entry] = field(default_factory=list)
    failed: list[Entry] = field(default_factory=list)
    pending: list[Entry] = field(default_factory=list)
    planned: list[Entry] = field(default_factory=list)  # dry run without --fetch
    renamed: list[tuple[str, str]] = field(default_factory=list)
    rename_failures: list[str] = field(default_factory=list)
    dropped: list[Entry] = field(default_factory=list)
    stopped_early: str = ""
    # The run stopped only because of failures that each belong to one
    # video (see failure_category); nothing says Drive or YouTube is failing.
    per_video_stop: bool = False
    unsaved: str = ""

    @property
    def reached(self) -> int:
        return (
            len(self.processed)
            + len(self.no_captions)
            + len(self.unavailable)
            + len(self.failed)
            + len(self.pending)
        )


@dataclass
class DriveState:
    """The folder listing, read once per run."""

    live: dict[str, dict]
    created_for: dict[str, list[dict]]


def _run(args, cfg, dry) -> int:
    return sync(args, cfg, dry).exit_code


def sync(args, cfg, dry) -> RunResult:
    drive = drive_service()
    docs_api = docs_service()
    try:
        manifest = Manifest.load_or_new(
            cfg.folder_id,
            args.manifest,
            # A queue job passes its folder from jobs.toml as --folder-id.
            folder_source=(
                "jobs.toml or --folder-id" if getattr(args, "folder_id", None) else "config.toml"
            ),
        )
    except ManifestError as exc:
        # About this manifest and its folder alone: other playlists, with
        # their own manifests, are unaffected (so a queue goes on).
        log.error(f"ERROR: {exc}")
        return RunResult(EXIT_UNUSABLE)

    try:
        folder = with_retry(
            lambda: (
                drive.files()
                .get(
                    fileId=cfg.folder_id,
                    fields="name,capabilities(canAddChildren)",
                    supportsAllDrives=True,
                )
                .execute()
            ),
            label="folder",
        )
    except API_ERRORS as exc:
        log.error(f"ERROR: could not read the Drive folder {cfg.folder_id}: {exc}")
        # Drive answers 404 for a folder that does not exist or is not
        # shared with this account. A network failure, a 5xx or exhausted
        # quota stops this run only. Anything else (sign-in, permission)
        # is not about this folder.
        if is_not_found(exc):
            return RunResult(EXIT_UNUSABLE)
        return drive_unreachable(exc)
    folder_name = folder["name"]

    # Check who is signed in and whether they can write here before any
    # write. A profile name is only a label for a token file.
    who = ""
    if cfg.account_email:
        try:
            who = auth.signed_in_email(drive)
        except API_ERRORS as exc:
            log.error(f"ERROR: could not check the signed-in account: {exc}")
            return drive_unreachable(exc)
        if who != cfg.account_email:
            log.error(
                f"REFUSING: profile '{cfg.account}' is signed in as {who or 'unknown'}, "
                f"but this run expects {cfg.account_email}."
            )
            return RunResult(EXIT_START)
    if not dry and folder.get("capabilities", {}).get("canAddChildren") is False:
        log.error(f"REFUSING: the signed-in account cannot add files to folder {folder_name!r}.")
        return RunResult(EXIT_UNUSABLE)

    log.info(f"{'[DRY RUN]' if dry else '[APPLY]'}")
    log.info(f"  account  : {cfg.account}" + (f" ({who})" if who else ""))
    log.info(f"  playlist : {cfg.playlist_url}")
    log.info(f"  folder   : {folder_name}")
    log.info(f"  format   : {cfg.file_format}")
    log.info(f"  manifest : {len(manifest.entries)} existing entries\n")

    try:
        videos = fetch.playlist(cfg.playlist_url, cfg.cookies_from_browser)
    except (fetch.Unavailable, fetch.PlaylistIncomplete) as exc:
        # An incomplete listing must not be treated as the playlist: it
        # would report most videos as removed and rename nothing correctly.
        log.error(f"ERROR: {exc}")
        return RunResult(EXIT_UNUSABLE)
    except (fetch.RateLimited, fetch.FetchFailed) as exc:
        log.error(f"ERROR: {exc}")
        return RunResult(EXIT_STOPPED)

    videos, repeats = fetch.unique(videos)
    log.info(
        f"Playlist has {len(videos)} videos."
        + (f" ({repeats} repeated entr{'y' if repeats == 1 else 'ies'} skipped)" if repeats else "")
        + "\n"
    )
    playlist_ids = {v.video_id for v in videos}

    try:
        state = reconcile(manifest, drive, cfg.folder_id)
    except API_ERRORS as exc:
        log.error(f"ERROR: could not list the Drive folder: {exc}")
        return drive_unreachable(exc)

    todo = work_order([v for v in videos if not manifest.is_done(v.video_id)], manifest)
    if args.limit > 0:
        todo = todo[: args.limit]

    log.info(f"To process : {len(todo)}")
    log.info(
        f"Skipping   : {sum(1 for v in videos if manifest.is_done(v.video_id))} already complete\n"
    )

    result = RunResult(todo=len(todo))
    if dry and not getattr(args, "fetch", False):
        plan_videos(todo, result)
    else:
        process_videos(todo, cfg, manifest, state, drive, docs_api, dry, result)

    # Only when the manifest is being saved (a dry run lists them), and not
    # once the run has stopped for a systemic reason: every rename would
    # meet the same quota or outage. A stop caused only by per-video
    # failures says nothing about Drive, and renames make no YouTube calls,
    # so they still run.
    if (
        cfg.sync_renames
        and not result.unsaved
        and (not result.stopped_early or result.per_video_stop)
    ):
        sync_titles(videos, manifest, state, drive, docs_api, result, dry)

    # Recorded only now, so new entries get their stamp too.
    manifest.mark_seen(sorted(playlist_ids))

    # Videos in the manifest but no longer in the playlist. Reported only;
    # their transcripts may be the last surviving record.
    result.dropped = [
        e
        for vid, e in manifest.entries.items()
        if vid not in playlist_ids and e.status == COMPLETED
    ]

    report(result, manifest, dry)
    return result


def drive_unreachable(exc: Exception) -> RunResult:
    """The result when a Drive call before any write fails.

    A temporary failure (network, 5xx, rate limit or quota) stops the run
    with exit 2, for a later run to retry. Anything else, such as a
    rejected sign-in or a missing permission, is a set-up problem (exit 1).
    """
    if is_temporary(exc):
        log.error("This looks temporary (network, quota or a Drive outage); run again later.")
        return RunResult(EXIT_STOPPED)
    return RunResult(EXIT_START)


def work_order(todo: list, manifest: Manifest) -> list:
    """todo in the order a run takes it: new videos, then failed, then known empty.

    New videos (never tried) come first, then ones to retry after a
    failure, then ones already found to have no captions or to be
    unavailable; within each group the playlist order is kept. Otherwise
    videos that fail on every run would come first each time and stop the
    run, or fill a --limit, before the videos after them were reached.
    """

    def rank(video) -> int:
        entry = manifest.get(video.video_id)
        if entry is None:
            return 0
        return 2 if entry.status in (NO_CAPTIONS, UNAVAILABLE) else 1

    return sorted(todo, key=rank)


def failure_category(note: str) -> str:
    """The category of a failure, from the note it was recorded with.

    Throttling, a network or YouTube server error, and anything from Drive
    or unexpected are systemic. A premiere or live event that has not
    started, any other yt-dlp error, and several files already made for the
    video are per-video. Members-only, age-restricted, private and deleted
    videos are not failures at all: they are recorded as unavailable.
    """
    if note.startswith(RATE_LIMITED):
        return THROTTLED
    if note.startswith(f"{FETCH_FAILED}:"):
        why = note[len(FETCH_FAILED) + 1 :]
        if fetch._is_temporary(why):
            return NETWORK
        if NOT_STARTED.search(why):
            return PREMIERE
        return VIDEO_ERROR
    if SEVERAL_FILES in note:
        return DUPLICATES
    return DRIVE


def failed_as_before(before: Entry | None, entry: Entry) -> bool:
    """Whether entry is a per-video failure the same video also had last run.

    Such a failure belongs to the video, not to this run, so the circuit
    breaker does not count it: a few videos that fail on every run must
    not stop each run before it reaches the rest. The category is compared,
    not the message, because a message can change between runs ("Premieres
    in 3 days", then "in 2 days"). A systemic category always counts, even
    on a repeat: throttling, the network or a Drive error would meet every
    video after this one too.
    """
    if before is None or before.status != FAILED or entry.status != FAILED:
        return False
    category = failure_category(entry.note)
    return category in PER_VIDEO and failure_category(before.note) == category


def reconcile(manifest: Manifest, drive, folder_id: str) -> DriveState:
    """List the folder once and requeue completed entries whose file is gone.

    A manifest entry marked complete whose document has been deleted or
    trashed would otherwise be skipped forever. One folder listing is far
    cheaper than an existence check per entry.
    """
    listing = drive_mod.list_docs(drive, folder_id)
    log.debug(f"folder listing: {len(listing)} transcript files")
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
        log.warning(
            f"{len(missing)} manifest entries point at documents no longer "
            f"in Drive — they will be reprocessed:"
        )
        for e in missing[:10]:
            log.warning(f"  - {e.video_id}  {e.title[:50]}")
        if len(missing) > 10:
            log.warning(f"  ... and {len(missing) - 10} more")
        log.warning("")
        for e in missing:
            e.status = FAILED
            e.drive_file_id = ""
            e.note = "document missing from Drive; queued for reprocessing"
    return DriveState(live, created_for)


def plan_videos(todo, result: RunResult) -> None:
    """List what an --apply run would process, without contacting YouTube."""
    for i, video in enumerate(todo, 1):
        log.info(f"[{i}/{len(todo)}] {video.video_id}  {video.title[:56]}")
        result.planned.append(Entry(video_id=video.video_id, status="", title=video.title))


def process_videos(todo, cfg, manifest, state, drive, docs_api, dry, result: RunResult) -> None:
    """Fetch and upload each video in turn, saving the manifest after each."""
    base_delay = 60.0 / max(cfg.rate_limit_per_minute, 1)
    breaker = CircuitBreaker()
    started_at = time.time()
    live, created_for = state.live, state.created_for

    def checkpoint(entry: Entry) -> None:
        """Make a just-created file's ID durable before the next step."""
        manifest.record(entry)
        manifest.save()

    # Adaptive pacing. Every throttle slows the whole run, and the pace
    # never speeds back up within a run: returning to a rate YouTube has
    # just throttled would trip the limit again.
    throttle_state = {"count": 0, "multiplier": 1.0}

    def on_throttle():
        throttle_state["count"] += 1
        throttle_state["multiplier"] = min(throttle_state["multiplier"] * 1.5, 8.0)
        log.info(
            f"        pacing: {throttle_state['multiplier']:.1f}x slower "
            f"({throttle_state['count']} throttles this run)",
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
        log.info(f"[{i}/{len(todo)}] {video.title[:56]}{eta}")

        existing = manifest.get(video.video_id)
        before = replace(existing) if existing else None  # as the last run left it
        stats = None
        try:
            if (
                not dry
                and existing
                and existing.status == FORMAT_PENDING
                and existing.drive_file_id in live
            ):
                log.info("        styling the document uploaded earlier")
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
                    note=f"{len(created_for[video.video_id])} {SEVERAL_FILES}; review the folder",
                )
            else:
                entry, stats = process_one(
                    video, cfg, drive, docs_api, dry, on_throttle, checkpoint
                )
        except QuotaExhausted as exc:
            result.stopped_early = str(exc)
            log.warning(f"        STOPPING: {exc}")
            break
        except ManifestSaveError as exc:
            result.unsaved = f"{exc} (while recording {video.video_id})"
            break
        except Exception as exc:
            # One unexpected failure must not end a long run. It is
            # recorded in the manifest and counted by the circuit breaker.
            entry = Entry(
                video_id=video.video_id, status=FAILED, title=video.title, note=str(exc)[:200]
            )

        if entry.status == COMPLETED:
            note = (
                f"{stats['raw_lines']}->{stats['kept_lines']} lines, {stats['words']} words"
                if stats
                else f"{entry.word_count} words"
            )
            log.info(f"        ok   ({note})")
            result.processed.append(entry)
            breaker.record_success()
        elif entry.status == NO_CAPTIONS:
            log.info("        skip (no captions)")
            result.no_captions.append(entry)
            breaker.record_success()  # not a failure; the video simply has none
        elif entry.status == UNAVAILABLE:
            log.info(f"        skip ({entry.note})")
            result.unavailable.append(entry)
            breaker.record_success()  # permanent, and not our fault
        elif entry.status == FORMAT_PENDING:
            log.warning(f"        uploaded, {entry.note}")
            result.pending.append(entry)
            breaker.record_failure(entry.note)
        elif failed_as_before(before, entry):
            log.warning(
                f"        FAIL ({entry.note}); {failure_category(entry.note)}, "
                "the same as last run: not counted"
            )
            result.failed.append(entry)
        else:
            log.warning(f"        FAIL ({entry.note})")
            result.failed.append(entry)
            breaker.record_failure(entry.note, per_video=failure_category(entry.note) in PER_VIDEO)

        manifest.record(entry)
        if not dry:
            try:
                manifest.save()  # incremental: an interrupted run resumes
            except ManifestSaveError as exc:
                result.unsaved = f"{exc} (after {video.video_id}" + (
                    f", Drive file {entry.drive_file_id})" if entry.drive_file_id else ")"
                )
                break

        if breaker.tripped:
            result.stopped_early = breaker.reason
            result.per_video_stop = breaker.per_video_only
            log.warning(f"\n        STOPPING: {breaker.reason}")
            break

        if i == len(todo):
            break
        delay = base_delay * throttle_state["multiplier"]
        log.debug(f"        {video.video_id}: {entry.status}; next video in {delay:.1f}s")
        time.sleep(delay)


def sync_titles(videos, manifest, state, drive, docs_api, result: RunResult, dry=False) -> None:
    """Rename files whose video was renamed on YouTube (a dry run only lists them).

    Uses each file's own stored type: a config change from txt to gdoc
    must not make old .txt files look like Docs.
    """
    live = state.live
    for video in videos:
        e = manifest.get(video.video_id)
        if not e or e.status != COMPLETED or not e.drive_file_id:
            continue
        # A deleted or private video keeps its slot in the playlist under a
        # placeholder title (fetch.TITLE_FIELD, if it has none). Syncing to
        # it would erase the one name left on what may be the last copy of
        # the transcript.
        if PLACEHOLDER_TITLE.match(video.title):
            continue
        wanted = fmt.normalize_title(video.title)
        if e.title != wanted and e.drive_file_id in live:
            if dry:
                result.renamed.append((e.title, wanted))
                continue
            stored = file_format_of(live[e.drive_file_id].get("mimeType", ""))
            try:
                drive_mod.rename(drive, e.drive_file_id, wanted, file_format=stored)
                if stored == "gdoc" and not drive_mod.update_title_line(
                    docs_api, e.drive_file_id, e.title, wanted
                ):
                    log.warning(
                        f"  renamed {video.video_id}; its header Title line was "
                        "not the expected text, so it was left as it is"
                    )
                result.renamed.append((e.title, wanted))
                e.title = wanted
            except QuotaExhausted as exc:
                # As in the upload loop: every further rename would only
                # retry against the same exhausted quota. Renames also run
                # after a per-video stop; quota is systemic, so this stop
                # replaces that one and exits 2, as any quota stop does.
                result.stopped_early = str(exc)
                result.per_video_stop = False
                log.warning(f"  STOPPING renames: {exc}")
                return
            except Exception as exc:
                result.rename_failures.append(video.video_id)
                log.warning(f"  rename failed for {video.video_id}: {exc}")


def _show(label, entries, fmt_fn) -> None:
    if not entries:
        return
    log.info(f"\n{label}")
    for e in entries[:25]:
        log.info(f"  - {fmt_fn(e)}")
    if len(entries) > 25:
        log.info(f"  ... and {len(entries) - 25} more")


def report(result: RunResult, manifest: Manifest, dry: bool) -> None:
    """Print the summary, save the manifest and set result.exit_code."""
    log.info("\n" + "=" * 64)
    if result.planned:
        log.info(f"Would fetch and upload : {len(result.planned)}")
    log.info(f"Processed   : {len(result.processed)}")
    log.info(f"No captions : {len(result.no_captions)}")
    log.info(f"Unavailable : {len(result.unavailable)}")
    log.info(f"Failed      : {len(result.failed)}")
    if result.pending:
        log.info(f"Formatting pending : {len(result.pending)}")
    if result.renamed or result.rename_failures:
        log.info(
            f"{'Would rename' if dry else 'Renamed     '}: {len(result.renamed)}"
            + (f" ({len(result.rename_failures)} failed)" if result.rename_failures else "")
        )
    log.info(f"Kept (no longer in playlist) : {len(result.dropped)}")

    _show(
        "No captions available — not processed, will retry on later runs:",
        result.no_captions,
        lambda e: f"{e.video_id}  {e.title[:55]}",
    )
    _show(
        "Unavailable — private, deleted, or restricted:",
        result.unavailable,
        lambda e: f"{e.video_id}  {e.title[:45]} ({e.note})",
    )
    _show(
        "Failed — will retry on the next run:",
        result.failed,
        lambda e: f"{e.video_id}  {e.note[:60]}",
    )
    _show(
        "Uploaded, formatting still to apply on the next run:",
        result.pending,
        lambda e: f"{e.video_id}  {e.drive_file_id}",
    )
    _show(
        "In Drive but no longer in the playlist (kept deliberately):",
        result.dropped,
        lambda e: f"{e.video_id}  {e.title[:55]}",
    )

    if result.renamed:
        log.info("\nWould rename:" if dry else "\nRenamed:")
        for old, new in result.renamed[:20]:
            log.info(f"  - {old[:40]} -> {new[:40]}")

    if dry:
        log.info("\nDry run — nothing uploaded, manifest not written.")
        if result.planned:
            log.info("Captions were not downloaded; add --fetch to try them too.")
        log.info("Re-run with --apply to process.")
    elif not result.unsaved:
        try:
            manifest.save()
            log.info(f"\nManifest saved: {len(manifest.entries)} entries")
        except ManifestSaveError as exc:
            result.unsaved = str(exc)

    if result.unsaved:
        log.error("\n" + "!" * 64)
        log.error("MANIFEST NOT SAVED — RUN STOPPED")
        log.error(f"  {result.unsaved}")
        log.error("  The last saved manifest is unchanged. No further uploads were")
        log.error("  started. Files created in this run carry their video ID, so the")
        log.error("  next run finds them instead of uploading again. Fix the disk or")
        log.error("  permissions problem, then re-run.")
        log.error("!" * 64)
        result.exit_code = EXIT_UNSAVED
    elif result.stopped_early and result.per_video_stop:
        # Every failure that tripped the breaker belongs to its own video,
        # so nothing says YouTube or Drive is failing: exit 4, like any run
        # with failed videos, and a queue goes on to its next job. The next
        # run does not count these videos again (if they fail the same
        # way) and goes on to the ones after them.
        log.warning("\n" + "!" * 64)
        log.warning("RUN STOPPED AFTER REPEATED PER-VIDEO FAILURES")
        log.warning(f"  {result.stopped_early}")
        log.warning(f"  Reached {result.reached} of {result.todo}.")
        log.warning(
            "  Each failure was about its own video (a premiere not yet out, a "
            "yt-dlp error about that video, several files for one video), not "
            "YouTube or Drive. The next run retries them and goes on to the rest."
        )
        log.warning("!" * 64)
        result.exit_code = EXIT_PARTIAL
    elif result.stopped_early:
        log.error("\n" + "!" * 64)
        log.error("RUN STOPPED EARLY")
        log.error(f"  {result.stopped_early}")
        log.error(f"  Reached {result.reached} of {result.todo}.")
        log.error(
            "  The manifest is accurate for what completed. Re-run to "
            "resume from where this stopped."
        )
        log.error("!" * 64)
        result.exit_code = EXIT_STOPPED
    elif result.failed or result.pending or result.rename_failures:
        result.exit_code = EXIT_PARTIAL
    else:
        result.exit_code = EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
