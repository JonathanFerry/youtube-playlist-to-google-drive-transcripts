#!/usr/bin/env python3
"""
dedupe.py - move verified duplicate transcripts in a Drive folder to Trash.

Duplicates arise when two runs write the same playlist into the same
folder at once: each writes a complete transcript for every video.

Two different videos can share a title, so a file is only proposed for
Trash when all of these hold:

  - the manifest belongs to this folder;
  - the file is NOT referenced by the manifest (every tracked file is
    protected, whatever its name);
  - its header names a video ID that the manifest tracks, under the same
    filename as the tracked copy;
  - its body is identical to the tracked copy's body (an edited copy is
    left for review, not trashed);
  - at apply time it is still in the folder, untrashed and unmodified
    since the preview, and the tracked copy still exists.

Everything else is listed for review and left alone. Files are moved to
Trash, never deleted: Drive keeps trash for 30 days.

    yt2drive dedupe --manifest playlist.json --folder-id XXX
    yt2drive dedupe --manifest playlist.json --folder-id XXX --apply

Like a sync run, it refuses to start when the token is signed in as an
account other than the expected one (--account-email, or auth.email in
config.toml for the configured profile).

Exit status:
  0    done, or nothing to do
  1    could not start: a bad command line or config, the manifest is
       missing, unreadable or belongs to another folder, the token
       belongs to another account, or the folder was not found or this
       account has no permission for it (one line naming its ID)
  2    a temporary failure: the network, a Drive outage, a rate limit or
       quota that outlasted the retries, or a token refresh that failed
       on the network; one line, try again later
  3    another run holds this folder
  4    finished, but a read or a move to Trash failed; run again to retry
  130  interrupted (Ctrl-C)
"""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import auth
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.auth import drive_service
from yt2drive.pipeline.drive import list_docs, read_text
from yt2drive.pipeline.exits import EXIT_OK, EXIT_PARTIAL, EXIT_START
from yt2drive.pipeline.lock import run_locked
from yt2drive.pipeline.manifest import ManifestError, manifest_name, read_data
from yt2drive.pipeline.paths import STATE_DIR
from yt2drive.pipeline.resilience import QuotaExhausted, stops_on_outage, with_retry


def load_tracked(manifest_path: Path, folder_id: str) -> dict[str, str]:
    """drive_file_id -> video_id for every tracked file.

    Raises SystemExit(EXIT_START) unless the manifest exists and belongs to this
    folder. A manifest for another folder would protect the wrong files.
    """
    if not manifest_path.exists():
        print(f"missing manifest: {manifest_path}")
        raise SystemExit(EXIT_START)
    try:
        data = read_data(manifest_path)
    except ManifestError as exc:
        print(exc)
        raise SystemExit(EXIT_START) from None
    stored = data.get("folder_id", "")
    if stored != folder_id:
        print(
            "REFUSING: the manifest does not belong to this folder.\n"
            f"  manifest folder : {stored or '(none recorded)'}\n"
            f"  --folder-id     : {folder_id}"
        )
        raise SystemExit(EXIT_START)
    return {
        e["drive_file_id"]: vid
        for vid, e in data.get("entries", {}).items()
        if e.get("drive_file_id")
    }


def plan(drive, docs: list[dict], tracked: dict[str, str]):
    """Return (to_trash, review). Reads only; changes nothing.

    to_trash: list of (doc, keeper_doc) pairs, each a verified copy.
    review:   list of (doc, reason) pairs left alone.
    """
    by_id = {d["id"]: d for d in docs}
    keeper_for_video = {vid: by_id[fid] for fid, vid in tracked.items() if fid in by_id}

    by_name: dict[str, list[dict]] = defaultdict(list)
    for d in docs:
        by_name[d["name"]].append(d)

    texts: dict[str, tuple[dict, str] | None] = {}

    def body_of(doc):
        if doc["id"] not in texts:
            try:
                texts[doc["id"]] = fmt.split_document(
                    read_text(drive, doc["id"], doc.get("mimeType", ""))
                )
            except QuotaExhausted:
                raise  # exhausted quota or a full Drive: stop, exit 2 (stops_on_outage)
            except Exception as exc:
                print(f"  could not read {doc['name'][:50]}: {str(exc)[:70]}")
                texts[doc["id"]] = None
        return texts[doc["id"]]

    to_trash, review = [], []
    for group in by_name.values():
        if len(group) < 2:
            continue
        for doc in group:
            if doc["id"] in tracked:
                continue  # tracked files are never candidates
            parsed = body_of(doc)
            if parsed is None:
                review.append((doc, "could not be read"))
                continue
            fields, body = parsed
            vid = fields.get("Video ID", "")
            keeper = keeper_for_video.get(vid)
            if not vid:
                review.append((doc, "no video ID in its header"))
            elif keeper is None:
                review.append((doc, f"video {vid} has no tracked copy in this folder"))
            elif keeper["name"] != doc["name"] or keeper.get("mimeType") != doc.get("mimeType"):
                review.append((doc, f"tracked copy of {vid} has another name or format"))
            else:
                kept = body_of(keeper)
                if kept is None:
                    review.append((doc, "tracked copy could not be read"))
                elif kept[0].get("Video ID") != vid or kept[1] != body:
                    review.append((doc, "differs from the tracked copy (may hold edits)"))
                else:
                    to_trash.append((doc, keeper))
    return to_trash, review


def still_safe(drive, doc: dict, keeper: dict, folder_id: str) -> str:
    """Re-check a planned trash at apply time. Returns '' or the reason not to."""
    fields = "parents,trashed,modifiedTime"

    def get(file_id):
        return with_retry(
            lambda: (
                drive.files().get(fileId=file_id, fields=fields, supportsAllDrives=True).execute()
            ),
            label="recheck",
        )

    now = get(doc["id"])
    if now.get("trashed") or folder_id not in now.get("parents", []):
        return "no longer in the folder"
    if doc.get("modifiedTime") and now.get("modifiedTime") != doc["modifiedTime"]:
        return "changed since the preview"
    kept = get(keeper["id"])
    if kept.get("trashed") or folder_id not in kept.get("parents", []):
        return "the tracked copy is no longer in the folder"
    # If the tracked copy was edited, the duplicate may be the last
    # unedited original.
    if keeper.get("modifiedTime") and kept.get("modifiedTime") != keeper["modifiedTime"]:
        return "the tracked copy changed since the preview"
    return ""


@plog.handles_ctrl_c("yt2drive dedupe")
@stops_on_outage("yt2drive dedupe")
def main() -> int:
    ap = args_mod.command_parser("Move verified duplicate transcripts to Trash.", __doc__)
    ap.add_argument(
        "--manifest",
        type=manifest_name,
        required=True,
        help="the folder's manifest, e.g. playlist.json",
    )
    ap.add_argument("--folder-id", required=True, help="the Drive folder to clean")
    ap.add_argument("--apply", action="store_true", help="move verified copies to Trash")
    ap.add_argument("--show", type=int, default=8, help="examples to print")
    auth.add_account_arguments(ap)
    args = ap.parse_args()
    if args.account:
        auth.set_profile(args.account)

    try:
        tracked = load_tracked(STATE_DIR / args.manifest, args.folder_id)
    except SystemExit as exc:
        return int(exc.code or EXIT_START)

    if args.apply:
        return run_locked(args.folder_id, f"dedupe {args.manifest}", lambda: _dedupe(args, tracked))
    return _dedupe(args, tracked)


def _dedupe(args, tracked) -> int:
    drive = drive_service()
    refusal = auth.refuse_wrong_account(drive, args.account, getattr(args, "account_email", None))
    if refusal:
        print(refusal)
        return EXIT_START
    docs = list_docs(drive, args.folder_id)
    to_trash, review = plan(drive, docs, tracked)

    print(f"{'[APPLY]' if args.apply else '[DRY RUN]'} {args.manifest}")
    print(f"  documents in Drive     : {len(docs)}")
    print(f"  tracked by manifest    : {len(tracked)} (never trashed)")
    print(f"  verified copies        : {len(to_trash)}")
    print(f"  left for review        : {len(review)}")

    if review:
        print("\n  left alone, for review:")
        for doc, why in review[: max(args.show, 0) or len(review)]:
            print(f"    {doc['name'][:50]}  ({why})")
        if args.show and len(review) > args.show:
            print(f"    ... and {len(review) - args.show} more")

    if not to_trash:
        print("\n  nothing to trash")
        return EXIT_OK

    print("\n  verified copies of a tracked transcript:")
    for doc, keeper in to_trash[: args.show]:
        print(f"    {doc['name'][:50]}  (keeps {keeper['id']})")
    if len(to_trash) > args.show:
        print(f"    ... and {len(to_trash) - args.show} more")

    if not args.apply:
        print("\nDry run — nothing trashed. Re-run with --apply.")
        return EXIT_OK

    print()
    done, failed, skipped = 0, 0, 0
    for doc, keeper in to_trash:
        try:
            why = still_safe(drive, doc, keeper, args.folder_id)
            if why:
                skipped += 1
                print(f"  SKIPPED {doc['name'][:40]}: {why}")
                continue
            with_retry(
                lambda: (
                    drive.files()
                    .update(fileId=doc["id"], body={"trashed": True}, supportsAllDrives=True)
                    .execute()
                ),
                label="trash",
            )
            done += 1
            if done % 100 == 0:
                print(f"  trashed {done}/{len(to_trash)}", flush=True)
        except QuotaExhausted:
            raise  # exhausted quota or a full Drive: stop, exit 2 (stops_on_outage)
        except Exception as exc:
            failed += 1
            print(f"  FAILED {doc['name'][:40]}: {str(exc)[:70]}")

    print(
        f"\n  trashed {done} of {len(to_trash)}"
        + (f", skipped {skipped}" if skipped else "")
        + (f", FAILED {failed}" if failed else "")
    )
    print("  Recoverable from Drive trash for 30 days.")
    return EXIT_PARTIAL if failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
