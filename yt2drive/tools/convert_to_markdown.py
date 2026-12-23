#!/usr/bin/env python3
"""
convert_to_markdown.py - turn existing .txt transcripts into Markdown, in place.

Each plain-text transcript is downloaded, its header and body are read
with the same parser the pipeline uses, and the file is overwritten with
the Markdown form and renamed from TITLE.txt to
"Markdown: TITLE". The file ID does not
change, so links, the manifest and Drive's revision history all carry
over; Drive keeps the old text as a prior revision. Nothing is deleted
and nothing is duplicated.

Only files the job's manifest tracks are converted, and only when the
manifest belongs to that job's folder. A file is skipped, and listed, if
its header cannot be read, carries fields this tool did not write, names
a video ID that disagrees with the manifest, or if the converted body or
word count would differ from the original: those need a person, not a
guess.

    yt2drive convert-to-markdown                      # dry run, all jobs
    yt2drive convert-to-markdown --apply --limit 5    # first 5 files
    yt2drive convert-to-markdown --apply --job FirstPlaylist

Without a jobs.toml, the folder in config.toml and manifest.json are used.
A job's email (or auth.email in config.toml) must match the signed-in
account, as for sync.

Exit status:
  0    done
  1    could not start: a bad command line or config, no job by that name,
       a job for another account, the token belongs to another account,
       or a job's folder was not found or this account has no permission
       for it (one line naming its ID)
  2    a temporary failure: the network, a Drive outage, a rate limit or
       quota that outlasted the retries, a full Drive (it stops at the
       first file), or a token refresh that failed on the network; one
       line, try again later
  3    another run holds a job's folder
  4    finished, but some files or jobs need attention (listed at the end,
       for example a job whose manifest is missing or unreadable)
  130  interrupted (Ctrl-C)
"""

from __future__ import annotations

import sys
import time

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import auth
from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.auth import drive_service
from yt2drive.pipeline.drive import FORMATS, download_text, file_name, q_literal, replace_content
from yt2drive.pipeline.exits import EXIT_LOCKED, EXIT_OK, EXIT_PARTIAL, EXIT_START
from yt2drive.pipeline.lock import AlreadyRunning, FolderLock
from yt2drive.pipeline.manifest import ManifestError, read_data
from yt2drive.pipeline.paths import CONFIG_DIR, STATE_DIR
from yt2drive.pipeline.resilience import QuotaExhausted, stops_on_outage, with_retry
from yt2drive.queue import read_jobs

MD_MIME = FORMATS["md"][1]
KNOWN_FIELDS = {"Title", "Video ID", "URL", "Words", "Source"}


def list_txt(drive, folder_id: str) -> list[dict]:
    files, token = [], None
    while True:
        resp = with_retry(
            lambda: (
                drive.files()
                .list(
                    q=f"{q_literal(folder_id)} in parents and trashed = false "
                    "and mimeType = 'text/plain'",
                    fields="nextPageToken, files(id,name)",
                    pageSize=1000,
                    pageToken=token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            ),
            label="list",
        )
        files.extend(resp.get("files", []))
        token = resp.get("nextPageToken")
        if not token:
            return sorted(files, key=lambda f: f["name"].lower())


def convert_one(drive, f: dict, by_file: dict, apply: bool) -> tuple[str, str]:
    """Returns (outcome, detail). outcome: converted | would-convert | skip."""
    text = download_text(drive, f["id"])
    fields, body = fmt.split_document(text)
    if not fields or not body:
        return "skip", "header or body not recognised"
    extra = set(fields) - KNOWN_FIELDS
    if extra:
        return "skip", f"header has fields this tool did not write: {sorted(extra)}"

    vid = fields.get("Video ID", "")
    entry = by_file.get(f["id"])
    if not entry:
        return "skip", "not tracked by this job's manifest"
    if vid and entry["video_id"] != vid:
        return "skip", f"header video ID {vid} != manifest {entry['video_id']}"
    vid = vid or entry["video_id"]

    # The manifest title is kept in step with YouTube renames; a .txt
    # header's Title line is not, so it may be stale.
    title = (entry or {}).get("title") or fields.get("Title", "")
    source = fields.get("Source") or fmt.SOURCE_CAPTIONS
    md = fmt.build_markdown(title, vid, body, source)

    old_words = fields.get("Words", "")
    new_words = fmt.parse_header(md).get("Words", "")
    if old_words and old_words != new_words:
        return "skip", f"word count would change {old_words} -> {new_words}"
    if fmt.split_document(md)[1] != body:
        return "skip", "the converted body would differ from the original"

    name = file_name(f["name"].removesuffix(".txt"), "md")
    if not apply:
        return "would-convert", name
    replace_content(drive, f["id"], md, name, MD_MIME)
    return "converted", name


def run_job(drive, job: dict, apply: bool, limit: int) -> dict:
    manifest_path = STATE_DIR / f"{job['name'].lower()}.json"
    try:
        data = read_data(manifest_path) if manifest_path.exists() else {}
    except ManifestError as exc:
        print(f"\n{job['name']}: SKIPPED — {exc}", flush=True)
        return {
            "counts": {"error": 1},
            "problems": [("-", manifest_path.name, "skip", "manifest unreadable")],
        }
    if data.get("folder_id") != job["folder_id"]:
        print(
            f"\n{job['name']}: SKIPPED — {manifest_path.name} is missing or belongs "
            "to another folder",
            flush=True,
        )
        return {
            "counts": {"error": 1},
            "problems": [
                ("-", manifest_path.name, "skip", "manifest missing or for another folder")
            ],
        }
    entries = data.get("entries", {})
    by_file = {e["drive_file_id"]: e for e in entries.values() if e.get("drive_file_id")}

    files = list_txt(drive, job["folder_id"])
    if limit > 0:
        files = files[:limit]
    print(f"\n{job['name']}: {len(files)} .txt files", flush=True)

    counts = {"converted": 0, "would-convert": 0, "skip": 0, "error": 0}
    problems = []
    for i, f in enumerate(files, 1):
        try:
            outcome, detail = convert_one(drive, f, by_file, apply)
        except QuotaExhausted:
            # A full Drive, or a rate limit that outlasted the retries,
            # refuses every write after this one: stop here (exit 2).
            raise
        except Exception as exc:
            outcome, detail = "error", str(exc)[:160]
        counts[outcome] += 1
        if outcome in ("skip", "error"):
            problems.append((f["id"], f["name"], outcome, detail))
            print(f"  {outcome.upper()} {f['name'][:60]}: {detail}", flush=True)
        if i % 100 == 0:
            print(f"  ...{i}/{len(files)}", flush=True)
        if apply:
            time.sleep(0.15)  # stay well under Drive's per-user write rate
    print(f"{job['name']}: {counts}", flush=True)
    return {"counts": counts, "problems": problems}


def load_jobs() -> list[dict]:
    """The jobs in jobs.toml or, without one, the single config.toml folder
    with its manifest.json."""
    path = CONFIG_DIR / "jobs.toml"
    if not path.exists():
        cfg = config_mod.load()
        return [{"name": "manifest", "folder_id": cfg.folder_id, "playlist_url": cfg.playlist_url}]
    return read_jobs(path)


@plog.handles_ctrl_c("yt2drive convert-to-markdown")
@stops_on_outage("yt2drive convert-to-markdown")
def main() -> int:
    ap = args_mod.command_parser("Convert tracked .txt transcripts to Markdown in place.", __doc__)
    ap.add_argument("--apply", action="store_true", help="overwrite files (default: dry run)")
    ap.add_argument("--job", help="one job name from jobs.toml (default: all)")
    ap.add_argument(
        "--limit", type=config_mod.non_negative_int, default=0, help="first N files per job"
    )
    args = ap.parse_args()

    jobs = load_jobs()
    if args.job:
        jobs = [j for j in jobs if j["name"].lower() == args.job.strip().lower()]
        if not jobs:
            print(f"no job named {args.job}")
            return EXIT_START

    # Every job here writes as the account in config.toml; refuse a job
    # that names a different one rather than act as the wrong account.
    # Only the account is read here; each job names its own folder.
    account = config_mod.load(allow_placeholders=True).account
    other = [j["name"] for j in jobs if j.get("account", account) != account]
    if other:
        print(
            f"jobs {other} use a different account than config.toml ({account}); "
            "run them separately"
        )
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
    all_problems = []
    for job in jobs:
        try:
            with FolderLock(job["folder_id"], f"{job['name'].lower()}.json"):
                res = run_job(drive, job, args.apply, args.limit)
        except AlreadyRunning as exc:
            print(f"\n{job['name']}: REFUSING — {exc}")
            return EXIT_LOCKED
        for k, v in res["counts"].items():
            totals[k] = totals.get(k, 0) + v
        all_problems += [(job["name"], *p) for p in res["problems"]]

    print(f"\nTOTAL {totals}")
    if all_problems:
        print("\nNeeds attention:")
        for job, fid, name, outcome, detail in all_problems:
            print(f"  [{job}] {name[:60]} ({fid}): {outcome}: {detail}")
    return EXIT_PARTIAL if all_problems else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
