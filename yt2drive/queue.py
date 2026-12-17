"""
queue.py - work through several playlists in series.

Each job runs the pipeline (yt2drive.sync) in its own process, with its
own manifest and its own settings passed explicitly on the command line. config.toml is read once
as the base and never written: a job that names no account gets the base
account, not whichever account the previous job used.

Every job is checked before the first one starts, by the dry run too:
names must be distinct and safe as file names, two jobs may not share a
destination folder, and each folder ID, playlist URL, file format and
account must be one a single sync would accept.

A job that stops early stops the QUEUE, not just itself. A sync exits 2
when its circuit breaker trips or quota runs out, and that almost always
means something systemic: expired credentials, exhausted quota, no
network. Continuing would burn through the remaining playlists producing
the same failure thousands of times. A job that finishes with a few
failed items (exit 4) does not stop the queue; it is reported.

    yt2drive queue            # show the plan and current state
    yt2drive queue --apply    # run it

(python run_queue.py from a code checkout is the same.)
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline import lock, paths
from yt2drive.pipeline import log as plog

log = plog.get("queue")

# The folder holding the yt2drive package, so a child process can import
# it whether the package is installed or run from a checkout.
BASE = Path(__file__).resolve().parents[1]
SYNC_MODULE = "yt2drive.sync"
CONFIG_DIR, STATE_DIR = paths.CONFIG_DIR, paths.STATE_DIR
JOBS_PATH = CONFIG_DIR / "jobs.toml"

JOB_KEYS = {"name", "folder_id", "playlist_url", "account", "email", "file_format"}
JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# A manifest is <name>.json in the state directory. These names would
# collide with the default manifest, an existing manifest, or credential
# and config files.
RESERVED = re.compile(r"^(manifest|production|config|jobs|credentials|token.*|client_secret.*)$")

EXIT_PARTIAL = 4  # sync: finished, some items failed (retryable)


def load_jobs() -> list[dict]:
    if not JOBS_PATH.exists():
        raise SystemExit(f"missing {JOBS_PATH}\nCopy jobs.example.toml to that path and edit it.")
    return validate_jobs(config_mod.read_toml(JOBS_PATH).get("job", []))


def validate_jobs(jobs: list[dict]) -> list[dict]:
    """Refuse the whole queue up front rather than fail at job 4 of 5.

    Returns the jobs with surrounding spaces stripped from every value and
    an empty account or file_format dropped, so every command that reads
    jobs.toml sees the same values. An empty email is kept: it turns the
    account check off.
    """
    names: dict[str, str] = {}
    folders: dict[str, str] = {}
    for i, job in enumerate(jobs, 1):
        where = f"jobs.toml job {i}"
        if not isinstance(job, dict):
            raise SystemExit(f"{where}: not a table")
        unknown = set(job) - JOB_KEYS
        if unknown:
            raise SystemExit(f"{where}: unknown keys {sorted(unknown)}")
        for key in ("name", "folder_id", "playlist_url"):
            if not isinstance(job.get(key), str) or not job[key].strip():
                raise SystemExit(f"{where}: {key} is required")
        for key in JOB_KEYS - {"name", "folder_id", "playlist_url"}:
            if key in job and not isinstance(job[key], str):
                raise SystemExit(f"{where}: {key} must be a string")
        name = job["name"]
        if not JOB_NAME.fullmatch(name) or RESERVED.match(name.lower()):
            raise SystemExit(f"{where}: name {name!r} cannot be used as a manifest name")
        if name.lower() in names:
            raise SystemExit(
                f"{where}: name {name!r} repeats {names[name.lower()]!r} "
                "(names are case-insensitive: they become manifest files)"
            )
        names[name.lower()] = name
        folder = job["folder_id"].strip()
        problem = config_mod.folder_id_problem(folder) or config_mod.playlist_url_problem(
            job["playlist_url"].strip()
        )
        # The same checks a single sync makes, so a typo stops the queue
        # here and not after the jobs before it have run.
        file_format = job.get("file_format", "").strip().lower()
        if not problem and file_format:
            problem = config_mod.file_format_problem(file_format)
        account = job.get("account", "").strip()
        if not problem and account:
            problem = config_mod.account_problem(account)
        if problem:
            raise SystemExit(f"{where}: {problem}")
        if folder in folders:
            raise SystemExit(
                f"{where}: {name!r} writes to the same folder as "
                f"{folders[folder]!r}; two jobs on one folder duplicate documents"
            )
        folders[folder] = name
    return [_normalised(job) for job in jobs]


def _normalised(job: dict) -> dict:
    out = {key: value.strip() for key, value in job.items()}
    if "file_format" in out:
        out["file_format"] = out["file_format"].lower()  # as config.toml reads it
    for key in ("account", "file_format"):
        if key in out and not out[key]:
            del out[key]
    return out


def job_settings(job: dict, base) -> dict:
    """The effective settings for one job, derived from the unchanged base.

    A job without an account uses the base account, and with it the base
    account's expected email. A job that names another account carries
    only its own email, if any.
    """
    account = job.get("account", "").strip() or base.account
    if "email" in job:
        email = job["email"].strip()
    else:
        email = base.account_email if account == base.account else ""
    return {
        "account": account,
        "account_email": email,
        "playlist_url": job["playlist_url"].strip(),
        "folder_id": job["folder_id"].strip(),
        "file_format": job.get("file_format", "").strip() or base.file_format,
    }


def check_accounts(jobs: list[dict], base) -> None:
    """Refuse the queue if a job would run as an account sync cannot use.

    A job without an account runs as config.toml's, which validate_jobs
    does not see.
    """
    for i, job in enumerate(jobs, 1):
        problem = config_mod.account_problem(job_settings(job, base)["account"])
        if problem:
            raise SystemExit(f"jobs.toml job {i} ({job['name']}): {problem}")


def child_command(job: dict, base, extra: list[str] | None = None) -> list[str]:
    s = job_settings(job, base)
    cmd = [
        sys.executable,
        "-u",
        "-m",
        SYNC_MODULE,
        "--apply",
        "--manifest",
        manifest_name(job),
        "--account",
        s["account"],
        "--playlist-url",
        s["playlist_url"],
        "--folder-id",
        s["folder_id"],
        "--file-format",
        s["file_format"],
    ]
    # Always passed, empty included, so the child never falls back to the
    # base account's email.
    cmd += ["--account-email", s["account_email"]]
    # Appended last, so "yt2drive.sync --apply" stays together for tools.status.
    return cmd + (extra or [])


def manifest_name(job: dict) -> str:
    return f"{job['name'].lower()}.json"


def manifest_count(job: dict) -> int:
    p = STATE_DIR / manifest_name(job)
    if not p.exists():
        return 0
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("entry_count", 0)
    except (OSError, json.JSONDecodeError):
        return 0


def run_job(job: dict, index: int, total: int, base=None, extra: list[str] | None = None) -> int:
    if base is None:
        base = config_mod.load(CONFIG_DIR / "config.toml")
    settings = job_settings(job, base)
    name = job["name"]
    started = datetime.now()

    log.info("\n" + "=" * 70)
    log.info(f"JOB {index}/{total}: {name}")
    log.info(f"  folder   : {job['folder_id']}")
    log.info(
        f"  account  : {settings['account']}"
        + (f" ({settings['account_email']})" if settings["account_email"] else "")
    )
    log.info(f"  manifest : {manifest_name(job)} ({manifest_count(job)} existing)")
    log.info(f"  started  : {started:%H:%M:%S}")
    log.info("=" * 70)

    proc = subprocess.run(child_command(job, base, extra), cwd=BASE)

    took = datetime.now() - started
    log.info(
        f"\n--- {name} finished in {str(took).split('.')[0]} "
        f"(exit {proc.returncode}, {manifest_count(job)} entries) ---",
    )
    return proc.returncode


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="actually run")
    ap.add_argument(
        "--wait-for-pid", type=int, default=0, help="wait for a running process to finish first"
    )
    plog.add_arguments(ap)
    args = ap.parse_args()
    plog.configure(args.verbose, args.quiet)

    # Both files are read and checked once, before anything runs.
    base = config_mod.load(CONFIG_DIR / "config.toml")
    jobs = load_jobs()
    if not jobs:
        log.info("No jobs in jobs.toml")
        return 1
    check_accounts(jobs, base)

    log.info(f"{len(jobs)} jobs queued:\n")
    for i, j in enumerate(jobs, 1):
        log.info(
            f"  {i}. {j['name']:12s} manifest={manifest_name(j):18s} "
            f"account={job_settings(j, base)['account']:12s} "
            f"({manifest_count(j)} entries so far)"
        )

    if not args.apply:
        log.info("\nDry run. Re-run with --apply to start.")
        return 0

    if args.wait_for_pid:
        log.info(f"\nWaiting for pid {args.wait_for_pid} to finish...")
        # A process owned by another user is alive too (PermissionError).
        while lock._pid_alive(args.wait_for_pid):
            time.sleep(30)
        log.info("It finished. Starting the queue.\n")

    queue_started = datetime.now()
    results = []

    for i, job in enumerate(jobs, 1):
        code = run_job(job, i, len(jobs), base, plog.child_flags(args))
        results.append((job["name"], code, manifest_count(job)))

        if code == EXIT_PARTIAL:
            log.info(
                f"\n  {job['name']}: finished with failed items; they retry on the "
                "next run. Continuing the queue.",
            )
        elif code != 0:
            log.error("\n" + "!" * 70)
            log.error(f"QUEUE STOPPED at job {i}/{len(jobs)}: {job['name']} exited {code}.")
            log.error("  The run could not start or stopped early, which is")
            log.error("  almost always systemic — credentials, quota, network.")
            log.error("  Continuing would repeat the same failure across every")
            log.error("  remaining playlist. Fix the cause, then re-run: each")
            log.error("  manifest resumes where it stopped.")
            log.error("!" * 70)
            break

    log.info("\n" + "=" * 70)
    log.info(f"QUEUE SUMMARY  (total {str(datetime.now() - queue_started).split('.')[0]})")
    for name, code, count in results:
        status = (
            "ok"
            if code == 0
            else "finished with failures"
            if code == EXIT_PARTIAL
            else f"STOPPED (exit {code})"
        )
        log.info(f"  {name:12s} {count:6d} entries   {status}")
    remaining = [j["name"] for j in jobs[len(results) :]]
    if remaining:
        log.info(f"  not started: {', '.join(remaining)}")
    log.info("=" * 70)

    if remaining or any(c not in (0, EXIT_PARTIAL) for _, c, _ in results):
        return 2
    return EXIT_PARTIAL if any(c == EXIT_PARTIAL for _, c, _ in results) else 0


if __name__ == "__main__":
    sys.exit(main())
