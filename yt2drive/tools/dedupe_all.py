#!/usr/bin/env python3
"""
dedupe_all.py - run dedupe across every configured job.

Reads jobs.toml, so no folder identifiers live in source. The manifest
name is derived from the job name the same way the queue derives it,
which keeps the two in step.

    yt2drive dedupe-all          # dry run
    yt2drive dedupe-all --apply  # trash verified duplicates

Each folder runs the same checks as a single-folder dedupe (see
tools/dedupe.py), with the same interpreter as this command.

Exit status:
  0    every job's folder was processed
  1    a bad command line, or jobs.toml is missing, invalid or empty
  N    a job's dedupe exited N (see yt2drive dedupe --help); the jobs
       after it were not processed
  130  interrupted (Ctrl-C)
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.exits import EXIT_OK, EXIT_START
from yt2drive.pipeline.paths import CONFIG_DIR
from yt2drive.queue import read_jobs

BASE = Path(__file__).resolve().parents[2]  # the folder holding the yt2drive package
JOBS_PATH = CONFIG_DIR / "jobs.toml"


@plog.handles_ctrl_c("yt2drive dedupe-all")
def main() -> int:
    ap = args_mod.command_parser("Run dedupe for every job in jobs.toml.", __doc__)
    ap.add_argument("--apply", action="store_true", help="move verified copies to Trash")
    apply = ap.parse_args().apply

    if not JOBS_PATH.exists():
        print(f"missing {JOBS_PATH}\nCopy jobs.example.toml to that path and edit it.")
        return EXIT_START

    jobs = read_jobs(JOBS_PATH)
    if not jobs:
        print("no jobs defined in jobs.toml")
        return EXIT_START

    for job in jobs:
        manifest = f"{job['name'].lower()}.json"
        cmd = [
            sys.executable,
            "-u",
            "-m",
            "yt2drive.tools.dedupe",
            "--manifest",
            manifest,
            "--folder-id",
            job["folder_id"],
            "--show",
            "0",
        ]
        if job.get("account"):
            # The job's own account, as the queue uses it. Without one,
            # dedupe falls back to config.toml, which the queue never edits.
            cmd += ["--account", job["account"]]
        if "email" in job:
            cmd += ["--account-email", job["email"]]
        if apply:
            cmd.append("--apply")

        print(f"\n{'=' * 60}\n{job['name']}  ({manifest})\n{'=' * 60}", flush=True)
        result = subprocess.run(cmd, cwd=BASE)
        if result.returncode != 0:
            print(f"  FAILED with exit {result.returncode} — stopping", flush=True)
            return result.returncode

    print("\nall folders processed", flush=True)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
