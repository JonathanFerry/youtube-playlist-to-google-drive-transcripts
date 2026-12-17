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

Needs pgrep (macOS, Linux). Alerts always go to ALERT.txt in the
state directory (pipeline/paths.py); the desktop notification and
speech are macOS extras and are skipped quietly elsewhere.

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
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.paths import STATE_DIR
from yt2drive.tools.status import QUEUE_WORKER, WORKER, can_list_processes, pgrep

# The folder holding the yt2drive package, for the re-arm command.
BASE = Path(__file__).resolve().parents[2]

# Any supervisor command line, not only one started with --apply.
ANY_SUPERVISOR = "yt2drive[. ]queue"

STALL_MINUTES = 20
LOG_DIR = STATE_DIR / "logs"


PGREP_MISSING = "The watchdog needs pgrep to see running processes, and it is not installed."


def alive(pattern: str) -> bool:
    try:
        proc = subprocess.run(pgrep(pattern), capture_output=True, text=True, errors="replace")
    except OSError:
        raise SystemExit(PGREP_MISSING) from None
    return bool(proc.stdout.strip())


def alert(title: str, message: str, speak: str) -> None:
    """Alert through a marker file, the log, a notification and speech.

    Sound and banners can be muted or missed, so ALERT.txt in the state
    directory is written first and stays until deleted.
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

    try:
        subprocess.run(
            [
                "osascript",
                "-e",
                "on run argv",
                "-e",
                "display notification (item 1 of argv) with title (item 2 of argv) "
                'sound name "Basso"',
                "-e",
                "end run",
                message,
                title,
            ],
            capture_output=True,
            timeout=10,
        )
        subprocess.run(["say", speak], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        # Notification and speech are conveniences; the marker file
        # above is the channel that must not fail.
        pass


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
        "--interval", type=int, default=120, help="seconds between checks (default 120)"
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
        return 1

    print(
        f"watchdog started {datetime.now():%H:%M:%S} — checking every "
        f"{args.interval}s, stall threshold {args.stall} min"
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
                        "transcript pipeline has stopped",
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
                        "supervisor died. the queue is broken",
                    )
                    warned.add("chain")
                    print(
                        f"  re-arm: mkdir -p {shlex.quote(str(LOG_DIR))} && "
                        f"cd {shlex.quote(str(BASE))} && "
                        f"nohup {shlex.quote(sys.executable)} -u -m yt2drive.queue --apply "
                        f"--wait-for-pid $(pgrep -f {shlex.quote(WORKER)} | head -1) "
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
                        "the run appears to be stalled",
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
        return plog.EXIT_INTERRUPTED


if __name__ == "__main__":
    raise SystemExit(main())
