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

A job whose failure is its own does not stop the queue: its playlist is
deleted or private or could not be listed completely, its folder is
missing or read-only, its manifest cannot be read or belongs to another
folder (sync exit 6), or another run holds its folder (exit 3). It is
recorded, the queue goes on to the next job, and the summary lists it. A
job that finishes with a few failed items (exit 4) is reported too.

A systemic failure stops the QUEUE, not just the job: a sign-in problem,
the account check, a missing yt-dlp or another start-up error (exit 1),
throttling, quota or the network (exit 2), a manifest that cannot be
saved (exit 5), or any other ending. Continuing would burn through the
remaining playlists producing the same failure each time. Ctrl-C stops
the queue too; the job it interrupted is given a few seconds to finish
cleanly, and the summary reports it as interrupted.

    yt2drive queue            # show the plan and current state
    yt2drive queue --apply    # run it

(python -m yt2drive queue from a source checkout is the same.)

Exit status:
  0    every job ran cleanly
  1    a bad command line, or config.toml or jobs.toml is invalid or lists
       no jobs; no job was started
  2    the queue stopped on a systemic failure (a job exited 1, 2 or 5,
       or ended any other way); the jobs after it were not started
  4    every job ran; in some, videos failed (or per-video failures
       stopped the job early), and the next run retries them
  6    the queue ran to the end, but at least one job failed on its own
       (its sync exited 3 or 6); the summary names it
  130  interrupted (Ctrl-C); the jobs after the interrupted one were not
       started
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline import lock, paths
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.exits import (
    EXIT_INTERRUPTED,
    EXIT_LOCKED,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_START,
    EXIT_STOPPED,
    EXIT_UNSAVED,
    EXIT_UNUSABLE,
)
from yt2drive.pipeline.manifest import ManifestError, manifest_name_problem, read_data

log = plog.get("queue")

# The folder holding the yt2drive package, so a child process can import
# it whether the package is installed or run from a checkout.
BASE = Path(__file__).resolve().parents[1]
SYNC_MODULE = "yt2drive.sync"
CONFIG_DIR, STATE_DIR = paths.CONFIG_DIR, paths.STATE_DIR
JOBS_PATH = CONFIG_DIR / "jobs.toml"

JOB_KEYS = {"name", "folder_id", "playlist_url", "account", "email", "file_format"}
JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# A manifest is <name>.json in the state directory, so a job name must not
# be the default manifest's, nor one the manifest rule refuses (credential
# and config files; see manifest.manifest_name_problem). Any other existing
# manifest is safe to share a name with: it records its folder, and a job
# for another folder is refused (sync exit 6).
RESERVED = {"manifest"}

# A job that ended with one of these says nothing about the jobs after
# it, so the queue goes on. Any other ending stops the queue: sign-in,
# the account check, a missing yt-dlp, throttling, quota, the network, a
# disk or state-directory error, Ctrl-C, or anything unexpected.
CONTINUE = {EXIT_OK, EXIT_PARTIAL, EXIT_LOCKED, EXIT_UNUSABLE}
OUTCOMES = {
    EXIT_OK: "ok",
    EXIT_START: "could not start (configuration, sign-in or account check)",
    EXIT_STOPPED: "stopped early (throttling, quota, a full Drive, the network or Drive errors)",
    EXIT_LOCKED: "another run holds its folder or manifest",
    EXIT_PARTIAL: "some videos failed; retried next run",
    EXIT_UNSAVED: "manifest could not be saved",
    EXIT_UNUSABLE: "playlist, folder or manifest cannot be used",
    EXIT_INTERRUPTED: "interrupted (Ctrl-C)",
}
# After Ctrl-C, how long a job may take to finish on its own (its lock
# released, its manifest saved) before it is told to stop, then ended.
CHILD_GRACE = 5.0


def outcome(code: int) -> str:
    """What a job's exit code means, for the summary."""
    return OUTCOMES.get(code, "interrupted or crashed")


def load_jobs() -> list[dict]:
    if not JOBS_PATH.exists():
        raise SystemExit(f"missing {JOBS_PATH}\nCopy jobs.example.toml to that path and edit it.")
    return read_jobs(JOBS_PATH)


def read_jobs(path: Path) -> list[dict]:
    """The checked jobs in a jobs.toml file (see validate_jobs)."""
    raw = config_mod.read_toml(path)
    for key in raw:
        if key != "job":
            problem = config_mod.unknown_problem(key, ["job"], "table ")
            raise SystemExit(f"jobs.toml: {problem} (each job is a [[job]] table)")
    return validate_jobs(raw.get("job", []))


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
        unknown = sorted(set(job) - JOB_KEYS)
        if unknown:
            problem = config_mod.unknown_problem(unknown[0], sorted(JOB_KEYS), "key ")
            raise SystemExit(f"{where}: {problem}")
        for key in ("name", "folder_id", "playlist_url"):
            if not isinstance(job.get(key), str) or not job[key].strip():
                raise SystemExit(f"{where}: {key} is required")
        for key in JOB_KEYS - {"name", "folder_id", "playlist_url"}:
            if key in job and not isinstance(job[key], str):
                raise SystemExit(f"{where}: {key} must be a string")
        name = job["name"]
        if (
            not JOB_NAME.fullmatch(name)
            or name.lower() in RESERVED
            or manifest_name_problem(f"{name}.json")
        ):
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
        for key in ("folder_id", "playlist_url"):
            problem = problem or config_mod.placeholder_problem(key, job[key])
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
    # status and watchdog recognise a queue job by --manifest, --account
    # and --account-email on a python -m yt2drive.sync command line.
    return cmd + (extra or [])


def manifest_name(job: dict) -> str:
    return f"{job['name'].lower()}.json"


def manifest_count(job: dict) -> int:
    p = STATE_DIR / manifest_name(job)
    if not p.exists():
        return 0
    try:
        count = read_data(p).get("entry_count", 0)
    except ManifestError:
        return 0
    return count if isinstance(count, int) else 0


def run_job(job: dict, index: int, total: int, base=None, extra: list[str] | None = None) -> int:
    if base is None:
        base = config_mod.load(CONFIG_DIR / "config.toml", allow_placeholders=True)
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

    code = run_child(child_command(job, base, extra))

    took = datetime.now() - started
    log.info(
        f"\n--- {name} finished in {str(took).split('.')[0]} "
        f"(exit {code}, {manifest_count(job)} entries) ---",
    )
    return code


def run_child(cmd: list[str]) -> int:
    """Run one job and return its exit status.

    On Ctrl-C the job is given time to clean up (Ctrl-C in a terminal
    reaches it too) before KeyboardInterrupt goes on up. It is never left
    running behind the queue.
    """
    proc = subprocess.Popen(cmd, cwd=BASE)
    try:
        return proc.wait()
    except KeyboardInterrupt:
        try:
            stop_child(proc)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        raise


def stop_child(proc: subprocess.Popen) -> None:
    """Let an interrupted job exit by itself; if it does not, stop it."""
    try:
        proc.wait(timeout=CHILD_GRACE)
        return
    except subprocess.TimeoutExpired:
        pass
    # Only the queue was interrupted. A POSIX job is sent Ctrl-C's signal,
    # so it unwinds as it would from a terminal; Windows has no such signal
    # for one process.
    if os.name == "nt":
        proc.terminate()
    else:
        proc.send_signal(signal.SIGINT)
    try:
        proc.wait(timeout=CHILD_GRACE)
    except subprocess.TimeoutExpired:
        pass  # run_child ends it


def main() -> int:
    try:
        return _main()
    except KeyboardInterrupt:
        return plog.interrupted("yt2drive queue")


def _main() -> int:
    ap = args_mod.command_parser("Process the playlists in jobs.toml in series.", __doc__)
    ap.add_argument("--apply", action="store_true", help="actually run")
    ap.add_argument(
        "--wait-for-pid", type=int, default=0, help="wait for a running process to finish first"
    )
    plog.add_arguments(ap)
    args = ap.parse_args()
    plog.configure(args.verbose, args.quiet)

    # Both files are read and checked once, before anything runs. Every
    # job names its own playlist and folder, so config.toml's are not used.
    base = config_mod.load(CONFIG_DIR / "config.toml", allow_placeholders=True)
    jobs = load_jobs()
    if not jobs:
        log.info("No jobs in jobs.toml")
        return EXIT_START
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
        return EXIT_OK

    if args.wait_for_pid:
        log.info(f"\nWaiting for pid {args.wait_for_pid} to finish...")
        # A process owned by another user is alive too (PermissionError).
        while lock._pid_alive(args.wait_for_pid):
            time.sleep(30)
        log.info("It finished. Starting the queue.\n")

    queue_started = datetime.now()
    results: list[tuple[str, int, int]] = []
    stopped = ""
    interrupted = False

    for i, job in enumerate(jobs, 1):
        try:
            code = run_job(job, i, len(jobs), base, plog.child_flags(args))
        except KeyboardInterrupt:
            # The job did start: it is reported as interrupted, not as
            # not started, since it may have written to Drive.
            interrupted = True
            stopped = "interrupted (Ctrl-C)"
            results.append((job["name"], EXIT_INTERRUPTED, manifest_count(job)))
            log.error(f"\nQUEUE STOPPED at job {i}/{len(jobs)}: {job['name']} was interrupted.")
            break
        results.append((job["name"], code, manifest_count(job)))

        if code == EXIT_OK:
            continue
        if code == EXIT_PARTIAL:
            log.info(
                f"\n  {job['name']}: some videos failed; they are retried on the "
                "next run. Continuing the queue.",
            )
        elif code in CONTINUE:
            log.warning(
                f"\n  {job['name']}: did not run: {outcome(code)} (exit {code}). "
                "This is about this job alone; continuing the queue.",
            )
        else:
            stopped = f"{job['name']} exited {code}: {outcome(code)}"
            log.error("\n" + "!" * 70)
            log.error(f"QUEUE STOPPED at job {i}/{len(jobs)}: {stopped}.")
            log.error("  This is systemic — sign-in, the account check, yt-dlp,")
            log.error("  quota, the network or the disk — so continuing would")
            log.error("  repeat the same failure across every remaining playlist.")
            log.error("  Fix the cause, then re-run: each manifest resumes where")
            log.error("  it stopped.")
            log.error("!" * 70)
            break

    log.info("\n" + "=" * 70)
    log.info(f"QUEUE SUMMARY  (total {str(datetime.now() - queue_started).split('.')[0]})")
    last = len(results) - 1
    for n, (name, code, count) in enumerate(results):
        status = outcome(code)
        if interrupted and n == last:
            status = "INTERRUPTED (Ctrl-C)"
        elif code not in (EXIT_OK, EXIT_PARTIAL):
            status = f"FAILED (exit {code}): {status}"
        log.info(f"  {name:12s} {count:6d} entries   {status}")
    remaining = [j["name"] for j in jobs[len(results) :]]
    if remaining:
        log.info(f"  not started: {', '.join(remaining)}")
    ran = results[:last] if interrupted else results
    failed = [name for name, code, _ in ran if code not in (EXIT_OK, EXIT_PARTIAL)]
    if failed:
        log.info(f"  failed: {', '.join(failed)}")
    if stopped:
        log.info(f"  queue stopped: {stopped}")
    log.info("=" * 70)

    if interrupted:
        return EXIT_INTERRUPTED
    if stopped:
        return EXIT_STOPPED
    if failed:
        return EXIT_UNUSABLE
    return EXIT_PARTIAL if any(c == EXIT_PARTIAL for _, c, _ in results) else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
