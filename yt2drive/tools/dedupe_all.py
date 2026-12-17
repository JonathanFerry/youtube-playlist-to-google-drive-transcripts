#!/usr/bin/env python3
"""
dedupe_all.py - run dedupe across every configured job.

Reads jobs.toml, so no folder identifiers live in source. The manifest
name is derived from the job name the same way run_queue.py derives it,
which keeps the two in step.

    python -m tools.dedupe_all          # dry run
    python -m tools.dedupe_all --apply  # trash verified duplicates

Each folder runs the same checks as a single-folder dedupe (see
tools/dedupe.py), with the same interpreter as this command.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.config import read_toml
from yt2drive.pipeline.paths import CONFIG_DIR
from yt2drive.queue import validate_jobs

BASE = Path(__file__).resolve().parents[2]  # the folder holding the yt2drive package
JOBS_PATH = CONFIG_DIR / "jobs.toml"


@plog.handles_ctrl_c("yt2drive dedupe-all")
def main() -> int:
    ap = args_mod.ArgumentParser(description="Run dedupe for every job in jobs.toml.")
    ap.add_argument("--apply", action="store_true", help="move verified copies to Trash")
    apply = ap.parse_args().apply

    if not JOBS_PATH.exists():
        print(f"missing {JOBS_PATH}\nCopy jobs.example.toml to that path and edit it.")
        return 1

    jobs = validate_jobs(read_toml(JOBS_PATH).get("job", []))
    if not jobs:
        print("no jobs defined in jobs.toml")
        return 1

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
            # The job's own account, as run_queue.py uses it. Without one,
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
