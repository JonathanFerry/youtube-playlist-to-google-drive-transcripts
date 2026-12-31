"""
bootstrap.py - build an initial manifest from documents already in Drive.

Reads each transcript in the destination folder and records it as
completed. Without this, the first pipeline run would treat every
existing transcript as missing and reprocess the entire playlist.

A file is adopted only when it is a complete transcript in this tool's
format: a header with a well-formed video ID, the matching canonical URL,
the delimiter (or front matter), a non-empty body, and a word count that
agrees with that body. A notes file that merely mentions a YouTube link
is not a transcript; recording it as one would make the next run skip
the real video.

Legacy documents whose header ID is malformed can be matched to the
playlist by title, but two videos can share a title, so those matches
are only suggested unless --accept-title-matches is given. An existing
manifest record that points at another file is never replaced.

Read-only against Drive. Writes only manifest.json, and only with --apply.

    yt2drive bootstrap                    # dry run, current config folder
    yt2drive bootstrap --apply            # write the manifest
    yt2drive bootstrap --folder-id XXX    # override the config folder

Exit status:
  0    done (with --apply, the manifest was written)
  1    could not start: a bad command line, config, sign-in, a manifest
       that cannot be read or belongs to another folder, or a folder that
       was not found or this account has no permission for (one line
       naming its ID)
  2    a temporary failure: the network, a Drive outage, a rate limit or
       quota that outlasted the retries, or a token refresh that failed
       on the network; one line, try again later
  3    another run holds this folder or this manifest
  5    the manifest could not be saved; nothing in Drive was changed
  130  interrupted (Ctrl-C)
"""

from __future__ import annotations

import re
import subprocess
import sys

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline import fetch
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.auth import drive_service
from yt2drive.pipeline.drive import list_docs, read_header
from yt2drive.pipeline.exits import EXIT_OK, EXIT_UNSAVED
from yt2drive.pipeline.lock import run_locked
from yt2drive.pipeline.manifest import (
    COMPLETED,
    Entry,
    Manifest,
    ManifestError,
    ManifestSaveError,
    manifest_name,
    manifest_path,
)
from yt2drive.pipeline.resilience import QuotaExhausted, stops_on_outage, with_retry

VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})")
URL_PREFIX = "https://www.youtube.com/watch?v="


def verified_video_id(fields: dict, body: str) -> tuple[str, str]:
    """(video_id, "") for a complete, self-consistent transcript header,
    else ("", reason). The ID, the URL and the body must all agree."""
    vid = fields.get("Video ID", "").strip()
    if not fmt.VIDEO_ID.fullmatch(vid):
        return "", f"malformed video ID {vid!r}"
    if fields.get("URL", "").strip() != URL_PREFIX + vid:
        return "", "URL does not match the video ID"
    if not body.strip():
        return "", "empty body"
    words = fields.get("Words", "").strip()
    if words and words.isdigit() and int(words) != len(body.split()):
        return "", f"header says {words} words, body has {len(body.split())}"
    return vid, ""


def playlist_titles(playlist_url: str, cookies_browser: str = "") -> dict[str, str]:
    """Map normalised title -> video ID for every entry in the playlist.

    Used only as a fallback when a document's header carries a malformed
    video ID. Titles that appear more than once are dropped, so an
    ambiguous match is never silently resolved.
    """
    cmd = [fetch.YTDLP, *fetch.COMMON_ARGS, "--flat-playlist", "--print"]
    cmd.append(f"%(id)s\t%({fetch.TITLE_FIELD})s")
    if cookies_browser:
        cmd += ["--cookies-from-browser", cookies_browser]
    cmd += ["--", playlist_url]

    try:
        proc = subprocess.run(
            cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=300
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"  (playlist lookup unavailable: {exc})")
        return {}
    if proc.returncode != 0:
        # A partial listing could hide a second video with the same title.
        print(f"  (playlist lookup incomplete: {proc.stderr.strip()[-160:]})")
        return {}
    out = proc.stdout

    seen: dict[str, str] = {}
    duplicated: set[str] = set()
    for line in out.splitlines():
        if "\t" not in line:
            continue
        vid, title = line.split("\t", 1)
        if not fmt.VIDEO_ID.fullmatch(vid):
            continue
        key = norm_title(title)
        if key in seen:
            duplicated.add(key)
        seen[key] = vid
    for key in duplicated:
        seen.pop(key, None)
    return seen


def norm_title(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


@plog.handles_ctrl_c("yt2drive bootstrap")
@stops_on_outage("yt2drive bootstrap")
def main() -> int:
    ap = args_mod.command_parser("Record the transcripts already in a Drive folder.", __doc__)
    ap.add_argument("--apply", action="store_true", help="write the manifest")
    ap.add_argument("--folder-id", default="", help="override config folder")
    ap.add_argument(
        "--manifest", type=manifest_name, default="manifest.json", help="default: manifest.json"
    )
    ap.add_argument(
        "--accept-title-matches",
        action="store_true",
        help="also record legacy documents matched only by title",
    )
    args = ap.parse_args()

    cfg = config_mod.load()
    folder_id = args.folder_id or cfg.folder_id
    if args.apply:
        return run_locked(
            folder_id,
            f"bootstrap {args.manifest}",
            lambda: _bootstrap(args, cfg, folder_id),
            manifest=manifest_path(args.manifest),
        )
    return _bootstrap(args, cfg, folder_id)


def _bootstrap(args, cfg, folder_id) -> int:
    drive = drive_service()
    meta = with_retry(
        lambda: (
            drive.files().get(fileId=folder_id, fields="name", supportsAllDrives=True).execute()
        ),
        label="folder",
    )

    print(f"{'[APPLY]' if args.apply else '[DRY RUN]'} folder: {meta['name']}")
    print(f"          id: {folder_id}\n")

    files = list_docs(drive, folder_id)
    print(f"Found {len(files)} transcript files.\n")
    if not files:
        print("Nothing to bootstrap. An empty manifest is correct for a new folder.")

    try:
        manifest = Manifest.load_or_new(
            folder_id,
            args.manifest,
            folder_source="--folder-id" if args.folder_id else "config.toml",
        )
    except ManifestError as exc:
        raise SystemExit(str(exc)) from None
    matched, duplicates, unparsed, conflicts = 0, [], [], []
    recovered = []
    seen_ids: dict[str, str] = {}
    title_index: dict[str, str] | None = None  # built lazily, only if needed

    for i, f in enumerate(files, 1):
        if i % 25 == 0:
            print(f"  ...{i}/{len(files)}")
        try:
            text = read_header(drive, f["id"], f.get("mimeType", ""), max_chars=0)
        except QuotaExhausted:
            raise  # exhausted quota or a full Drive: stop, exit 2 (stops_on_outage)
        except Exception as exc:
            unparsed.append((f["name"], f"read error: {exc}"))
            continue

        fields, body = fmt.split_document(text)
        if not fields:
            unparsed.append((f["name"], "not a transcript (no header and delimiter)"))
            continue

        vid, problem = verified_video_id(fields, body)
        if (
            problem
            and not VIDEO_ID_RE.search(fields.get("URL", ""))
            and not fmt.VIDEO_ID.fullmatch(fields.get("Video ID", ""))
        ):
            # Malformed header ID (for example, a stripped leading
            # underscore). A title match can suggest the right ID, but two
            # videos can share a title, so it is only a suggestion.
            if title_index is None:
                print("  (malformed header found; fetching playlist to suggest matches)")
                title_index = playlist_titles(cfg.playlist_url, cfg.cookies_from_browser)
            doc_title = fields.get("Title", "").strip() or f["name"]
            vid = title_index.get(norm_title(doc_title), "")
            if not vid or not body:
                unparsed.append((f["name"], "no valid video ID, and no unique title match"))
                continue
            recovered.append((f["name"], vid))
            if not args.accept_title_matches:
                continue
        elif problem:
            unparsed.append((f["name"], problem))
            continue

        if vid in seen_ids:
            duplicates.append((vid, seen_ids[vid], f["name"]))
            continue
        seen_ids[vid] = f["name"]

        existing = manifest.get(vid)
        if existing and existing.drive_file_id and existing.drive_file_id != f["id"]:
            conflicts.append((vid, existing.drive_file_id, f["name"]))
            continue

        source_text = fields.get("Source", "")
        # Any other source is a transcript made from the sound, whichever
        # model made it; a header without one is taken as captions.
        from_captions = not source_text or source_text.startswith("YouTube captions")
        kind = "captions" if from_captions else "asr"

        # The header title, not the filename: the filename carries an
        # extension or a prefix, and the next run would see that as a rename.
        title = fields.get("Title", "").strip() or re.sub(r"^Markdown: |\.(txt|md)$", "", f["name"])
        manifest.record(
            Entry(
                video_id=vid,
                status=COMPLETED,
                title=fmt.normalize_title(title),
                drive_file_id=f["id"],
                source=kind,
                word_count=len(body.split()),
                note="bootstrapped from existing Drive document",
            )
        )
        matched += 1

    print(f"\nMatched to a video ID : {matched}")
    print(
        f"  title-only matches  : {len(recovered)} "
        + (
            "(recorded, --accept-title-matches)"
            if args.accept_title_matches
            else "(suggested only; not recorded)"
        )
    )
    print(f"Kept existing record  : {len(conflicts)}")
    print(f"Could not parse       : {len(unparsed)}")
    print(f"Duplicate video IDs   : {len(duplicates)}")

    if recovered:
        print("\nMatched by title only — header IDs are malformed and should be repaired:")
        for name, vid in recovered[:20]:
            print(f"  - {name[:55]} -> {vid}")

    if unparsed:
        print(
            "\nNot recorded — a sync run will upload a new transcript for any of"
            " these videos still in the playlist, beside the file here:"
        )
        for name, why in unparsed[:30]:
            print(f"  - {name[:60]} ({why})")
        if len(unparsed) > 30:
            print(f"  ... and {len(unparsed) - 30} more")

    if conflicts:
        print("\nAlready recorded against another file — existing record kept:")
        for vid, existing_id, name in conflicts[:20]:
            print(f"  - {vid}: manifest has {existing_id}; also found {name[:40]}")

    if duplicates:
        print("\nTwo documents share a video ID:")
        for vid, first, second in duplicates[:20]:
            print(f"  - {vid}: {first[:40]} | {second[:40]}")

    by_source: dict[str, int] = {}
    for e in manifest.entries.values():
        by_source[e.source] = by_source.get(e.source, 0) + 1
    if by_source:
        print("\nBy source:", ", ".join(f"{k}={v}" for k, v in sorted(by_source.items())))

    if args.apply:
        try:
            manifest.save()
        except ManifestSaveError as exc:
            print(f"\nERROR: {exc}\nThe manifest was not written; nothing in Drive changed.")
            print("Fix the disk or permissions problem, then re-run with --apply.")
            return EXIT_UNSAVED
        print(f"\nWrote {manifest.path} ({len(manifest.entries)} entries)")
    else:
        print("\nDry run — nothing written. Re-run with --apply to save.")

    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
