#!/usr/bin/env python3
"""
rename_to_titles.py - make filenames match the source titles exactly.

Files that reached Drive by way of a local disk carry filenames a
filesystem would accept, not the titles they came from: colons, slashes,
pipes and question marks were stripped on the way through. Drive has no
such restriction, so the stripping bought nothing and lost information.

Each file's own header records the title it was made from, so this needs
no manifest and works on any folder, including ones this tool did not
create. Only files with a whole transcript header (a Title, a well-formed
Video ID and the delimiter line or front matter) are renamed; anything
else in the folder, such as your own notes, is left alone.

    yt2drive rename-to-titles --folder-id XXX
    yt2drive rename-to-titles --folder-id XXX --apply

Exit status:
  0    done
  1    could not start: a bad command line, the token belongs to another
       account, the folder is read-only, or it was not found or this
       account has no permission for it (one line naming its ID)
  2    a temporary failure: the network, a Drive outage, a rate limit or
       quota that outlasted the retries, or a token refresh that failed
       on the network; one line, try again later
  3    another run holds the folder
  4    finished, but a file could not be renamed; run again to retry
  130  interrupted (Ctrl-C)
"""

from __future__ import annotations

import sys
import time

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import auth
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.auth import drive_service
from yt2drive.pipeline.drive import (
    DOC_MIME,
    MD_MIMES,
    MD_PREFIX,
    file_name,
    list_docs,
    read_header,
)
from yt2drive.pipeline.exits import EXIT_OK, EXIT_PARTIAL, EXIT_START
from yt2drive.pipeline.lock import run_locked
from yt2drive.pipeline.resilience import QuotaExhausted, stops_on_outage, with_retry


def wanted_name(header: str, current: str, mime: str = "") -> str | None:
    """The filename this file should have, or None if it cannot be told.

    The name follows the file's stored type: a Google Doc is named by its
    title, a Markdown file "Markdown: TITLE", plain text TITLE.txt.
    """
    title = fmt.transcript_header(header).get("Title", "").strip()
    if not title:
        return None
    # The name sync gives a file with this title. Drive file names may
    # hold any character, a slash included, so the title is kept as it is.
    if mime == DOC_MIME:
        return file_name(title, "gdoc")
    md = mime in MD_MIMES or (
        not mime and (current.endswith(".md") or current.startswith(MD_PREFIX))
    )
    return file_name(title, "md" if md else "txt")


def with_video_id(want: str, video_id: str, mime: str) -> str:
    """want with " [videoId]" before its extension (only plain text has one)."""
    if mime != DOC_MIME and mime not in MD_MIMES and want.endswith(".txt"):
        return f"{want[:-4]} [{video_id}].txt"
    return f"{want} [{video_id}]"


def with_shared_titles_marked(readable: list[tuple[dict, str, str]]) -> list[tuple[dict, str]]:
    """(file, name) for each (file, header, wanted name).

    Two videos can share a title. One file in each such group keeps the
    plain name and the others get their video ID appended, so no file
    silently takes another's name. The one that keeps it is the file that
    already has the plain name, else the oldest; the choice does not
    depend on the order Drive lists files in, so a second run renames
    nothing.
    """
    groups: dict[str, list[tuple[dict, str, str]]] = {}
    for item in readable:
        groups.setdefault(item[2].lower(), []).append(item)
    out = []
    for group in groups.values():
        keeper = min(
            group,
            key=lambda item: (
                item[0]["name"] != item[2],
                item[0].get("createdTime", ""),
                item[0]["id"],
            ),
        )
        for f, head, want in group:
            vid = fmt.parse_header(head).get("Video ID", "")
            if f is not keeper[0] and vid:
                want = with_video_id(want, vid, f.get("mimeType", ""))
            out.append((f, want))
    return out


def rename(drive, file_id: str, name: str) -> None:
    with_retry(
        lambda: (
            drive.files()
            .update(fileId=file_id, body={"name": name}, supportsAllDrives=True)
            .execute()
        ),
        label="rename",
    )


@plog.handles_ctrl_c("yt2drive rename-to-titles")
@stops_on_outage("yt2drive rename-to-titles")
def main() -> int:
    ap = args_mod.command_parser("Rename files to the titles in their headers.", __doc__)
    ap.add_argument("--folder-id", required=True, help="the Drive folder")
    ap.add_argument("--apply", action="store_true", help="rename (default: dry run)")
    ap.add_argument("--show", type=int, default=10, help="examples to list (default 10)")
    ap.add_argument("--rate", type=int, default=60, help="renames per minute")
    auth.add_account_arguments(ap)
    args = ap.parse_args()
    if args.account:
        auth.set_profile(args.account)
    if args.apply:
        return run_locked(args.folder_id, "rename_to_titles", lambda: _rename_all(args))
    return _rename_all(args)


def _rename_all(args) -> int:
    drive = drive_service()
    refusal = auth.refuse_wrong_account(drive, args.account, args.account_email)
    if refusal:
        print(refusal)
        return EXIT_START

    meta = with_retry(
        lambda: (
            drive.files()
            .get(
                fileId=args.folder_id,
                fields="name,capabilities(canEdit,canAddChildren)",
                supportsAllDrives=True,
            )
            .execute()
        ),
        label="meta",
    )

    can_edit = meta.get("capabilities", {}).get("canEdit")
    print(f"{'[APPLY]' if args.apply else '[DRY RUN]'} {meta.get('name')}")
    print(f"  write access: {can_edit}")
    if args.apply and not can_edit:
        print("\n  This account cannot modify that folder. Either grant it")
        print("  editor access, or set auth.account in config.toml to a")
        print("  profile for an account that has it.")
        return EXIT_START

    files = list_docs(drive, args.folder_id, with_created=True)
    print(f"  files       : {len(files)}\n")

    readable, unreadable = [], []
    for i, f in enumerate(files, 1):
        if i % 200 == 0:
            print(f"  ...read {i}/{len(files)}", flush=True)
        try:
            head = read_header(drive, f["id"], f.get("mimeType", ""))
        except QuotaExhausted:
            raise  # exhausted quota or a full Drive: stop, exit 2 (stops_on_outage)
        except Exception as exc:
            unreadable.append((f["name"], str(exc)[:60]))
            continue
        want = wanted_name(head, f["name"], f.get("mimeType", ""))
        if not want:
            unreadable.append((f["name"], "not a transcript (no transcript header)"))
            continue
        readable.append((f, head, want))

    changes, unchanged = [], 0
    for f, want in with_shared_titles_marked(readable):
        if want == f["name"]:
            unchanged += 1
        else:
            changes.append((f["id"], f["name"], want))

    print(f"\n  already correct : {unchanged}")
    print(f"  to rename       : {len(changes)}")
    print(f"  unreadable      : {len(unreadable)}")

    for name, why in unreadable[:5]:
        print(f"    - {name[:52]} ({why})")

    if changes:
        print("\n  examples:")
        for _fid, old, new in changes[: args.show]:
            print(f"    {old[:60]}")
            print(f"    -> {new[:60]}")
        if len(changes) > args.show:
            print(f"    ... and {len(changes) - args.show} more")

    if not args.apply:
        print("\nDry run — nothing renamed. Re-run with --apply.")
        return EXIT_OK

    if not changes:
        print("\n  nothing to do")
        return EXIT_OK

    print()
    delay = 60.0 / max(args.rate, 1)
    done, failed = 0, []
    for fid, old, new in changes:
        try:
            rename(drive, fid, new)
            done += 1
            if done % 100 == 0:
                print(f"  renamed {done}/{len(changes)}", flush=True)
        except QuotaExhausted:
            raise  # exhausted quota or a full Drive: stop, exit 2 (stops_on_outage)
        except Exception as exc:
            failed.append((old, str(exc)[:70]))
        time.sleep(delay)

    print(f"\n  renamed : {done} of {len(changes)}")
    print(f"  failed  : {len(failed)}")
    for old, why in failed[:10]:
        print(f"    - {old[:50]} ({why})")
    return EXIT_PARTIAL if failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
