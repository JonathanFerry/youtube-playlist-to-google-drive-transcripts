#!/usr/bin/env python3
"""
watchdog.py - notice a broken run without being asked.

status.py only reports when you run it, which means a failure sits
undetected until you happen to look. This polls and speaks up.

Three conditions, each needing a different response:

  CHAIN BROKEN - a queue's worker alive, its supervisor dead. The
                 current job finishes and nothing follows it. Easy to
                 miss: the log keeps scrolling and everything looks
                 healthy. A sync run on its own, with no queue, has no
                 supervisor to lose and is not reported.
  ALL STOPPED  - neither running. Either finished, or crashed.
  STALLED      - worker alive but no manifest write for a long time.
                 Hung rather than dead, which no process check catches.

    yt2drive watchdog                 # 2-minute polling
    yt2drive watchdog --interval 300  # every 5 minutes

Needs pgrep and ps (macOS, Linux). Alerts go to ALERT.txt in the state
directory (yt2drive/pipeline/paths.py) and to the watchdog's output. To
be told some other way too, set [watchdog] alert_command in config.toml
to a program to run with the alert text as its last argument (see
config.example.toml); nothing else is run unless it is set.

Exit status:
  1    a bad command line, or pgrep is not installed
  130  stopped with Ctrl-C (how it normally ends)
"""

from __future__ import annotations

import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.exits import EXIT_INTERRUPTED, EXIT_START
from yt2drive.pipeline.paths import STATE_DIR
from yt2drive.tools import status
from yt2drive.tools.status import ANY_SUPERVISOR, QUEUE_WORKER, WORKER, can_list_processes

# The folder holding the yt2drive package, for the re-arm command.
BASE = Path(__file__).resolve().parents[2]

STALL_MINUTES = 20
LOG_DIR = STATE_DIR / "logs"


PGREP_MISSING = "The watchdog needs pgrep to see running processes, and it is not installed."


def alive(kind: str) -> bool:
    """Whether a process of this kind (status.WORKER, ...) is running."""
    try:
        return status.find(kind) is not None
    except OSError:
        raise SystemExit(PGREP_MISSING) from None


def alert(title: str, message: str, command: list[str] | None = None) -> None:
    """Alert through a marker file, the output and, if set, alert_command.

    A notification can be muted or missed, so ALERT.txt in the state
    directory is written first and stays until deleted. The text is passed
    to the command as one argument, never through a shell.
    """
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {title}: {message}"
    print(f"\n{line}", flush=True)

    try:
        marker = STATE_DIR / "ALERT.txt"
        with marker.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass

    if not command:
        return
    try:
        subprocess.run([*command, message], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        # A convenience; the marker file above is the channel that must not fail.
        print(f"  alert_command failed: {exc}", flush=True)


def newest_manifest_age() -> float:
    """Minutes since any manifest was last written."""
    from yt2drive.tools.status import manifest_paths

    files = manifest_paths()
    if not files:
        return 0.0
    newest = max(p.stat().st_mtime for p in files)
    return (time.time() - newest) / 60


@plog.handles_ctrl_c("yt2drive watchdog")
def main() -> int:
    ap = args_mod.command_parser("Alert when a run breaks, stops or stalls.", __doc__)
    ap.add_argument(
        "--interval",
        type=config_mod.positive_int,
        default=120,
        help="seconds between checks, 1 or more (default 120)",
    )
    ap.add_argument(
        "--stall",
        type=int,
        default=STALL_MINUTES,
        help="minutes without a manifest write before alerting",
    )
    args = ap.parse_args()
    if not can_list_processes():
        print(PGREP_MISSING)
        return EXIT_START
    command = config_mod.alert_command()

    print(
        f"watchdog started {datetime.now():%H:%M:%S} — checking every "
        f"{args.interval}s, stall threshold {args.stall} min"
    )
    print(
        f"Alerts go to {STATE_DIR / 'ALERT.txt'}"
        + (f" and to {command[0]} (alert_command)" if command else "")
    )
    print("Ctrl-C stops watching. The runs are unaffected.\n", flush=True)

    warned = set()
    queue_seen = False  # a supervisor was running at some check
    try:
        while True:
            worker = alive(WORKER)
            supervisor = alive(ANY_SUPERVISOR)
            queue_seen = queue_seen or supervisor
            # The worker belongs to a queue if one was seen, or if the
            # queue started it (the watchdog may start after it died).
            queued = worker and (queue_seen or alive(QUEUE_WORKER))
            age = newest_manifest_age()
            stamp = datetime.now().strftime("%H:%M:%S")

            if not worker and not supervisor:
                if "done" not in warned:
                    alert(
                        "youtube-playlist-to-google-drive-transcripts",
                        "All processes stopped — finished or crashed",
                        command,
                    )
                    warned.add("done")
                    print("  check: yt2drive status", flush=True)
                time.sleep(args.interval)
                continue

            if queued and not supervisor:
                if "chain" not in warned:
                    alert(
                        "youtube-playlist-to-google-drive-transcripts",
                        "Supervisor died — nothing will run after this job",
                        command,
                    )
                    warned.add("chain")
                    print(
                        f"  re-arm: mkdir -p {shlex.quote(str(LOG_DIR))} && "
                        f"cd {shlex.quote(str(BASE))} && "
                        f"nohup {shlex.quote(sys.executable)} -u -m yt2drive.queue --apply "
                        f"--wait-for-pid {status.running(WORKER) or '<the sync pid>'} "
                        f"> {shlex.quote(str(LOG_DIR / 'queue_next.log'))} 2>&1 &",
                        flush=True,
                    )
            else:
                warned.discard("chain")

            if worker and age > args.stall:
                if "stall" not in warned:
                    alert(
                        "youtube-playlist-to-google-drive-transcripts",
                        f"No manifest write for {age:.0f} minutes — possibly hung",
                        command,
                    )
                    warned.add("stall")
            elif age < args.stall / 2:
                warned.discard("stall")

            state = "ok" if worker and (supervisor or not queued) else "DEGRADED"
            print(
                f"[{stamp}] {state}  worker={'y' if worker else 'n'} "
                f"supervisor={'y' if supervisor else 'n'} "
                f"last write {age:.0f} min ago",
                flush=True,
            )

            time.sleep(args.interval)
    except KeyboardInterrupt:
        # 130, as for any command stopped with Ctrl-C.
        print("\nwatchdog stopped (runs are unaffected)")
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    raise SystemExit(main())
