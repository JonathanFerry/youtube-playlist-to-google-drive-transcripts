#!/usr/bin/env python3
"""
status.py - one-glance progress across all runs.

    yt2drive status          # snapshot
    yt2drive status --watch  # refresh every 60s

Needs pgrep and ps (macOS, Linux) to show running processes. A run is
recognised by its command (yt2drive sync, python -m yt2drive sync or
python -m yt2drive.sync) and an --apply anywhere among its options; a
dry run writes nothing and is not shown. Folder locks held
by running commands are listed from the lock files. The current job's
position is read from the newest log in logs/ in the state directory, or
a /tmp/queue*.log owned by you; nothing writes these by itself, so
redirect a long run's output there (see docs/usage.md).

Checks a queue's supervisor separately from its worker. The log alone
will not tell you the chain is broken: a dead supervisor still leaves its
current child running, so everything looks fine until that child
finishes and nothing follows it. A sync run on its own has no supervisor.

Exit status:
  0    the snapshot was shown
  1    a bad command line
  130  --watch stopped with Ctrl-C
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline import lock
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.exits import EXIT_INTERRUPTED, EXIT_OK
from yt2drive.pipeline.manifest import ManifestError, read_data
from yt2drive.pipeline.paths import STATE_DIR

# What to look for among this user's processes (see matches): a sync run
# that writes, a queue that runs, any queue, and a sync the queue started.
WORKER = "sync --apply"
SUPERVISOR = "queue --apply"
ANY_SUPERVISOR = "queue"
QUEUE_WORKER = "sync --apply, started by the queue"
# The queue starts each job as python -m yt2drive.sync and always passes
# these options (see queue.child_command). A sync run on its own has no
# queue behind it, so a missing supervisor means nothing for it.
QUEUE_JOB_OPTIONS = ("--manifest", "--account", "--account-email")
# The module names a command can be started as: yt2drive sync, python -m
# yt2drive sync, python -m yt2drive.sync (how the queue starts each job).
COMMAND_MODULES = ("yt2drive", "yt2drive.cli", "yt2drive.__main__")
COMMAND_SCRIPTS = ("yt2drive", "yt2drive.exe")


def yt2drive_command(cmdline: str) -> tuple[str, str, list[str]] | None:
    """How a process command line runs a yt2drive command, if it does.

    Returns (how, command, arguments): how is "module" for python -m
    yt2drive.<command>, and "command" for yt2drive <command> or python -m
    yt2drive <command>. The line is split on spaces, as ps prints it.
    """
    words = cmdline.split()
    for i, word in enumerate(words):
        if word == "-m" and i + 1 < len(words):
            module = words[i + 1]
            if module in COMMAND_MODULES:
                rest = words[i + 2 :]
                return ("command", rest[0], rest[1:]) if rest else None
            if module.startswith("yt2drive."):
                return "module", module.rsplit(".", 1)[-1].replace("_", "-"), words[i + 2 :]
            return None  # python -m some other module
        if re.split(r"[\\/]", word)[-1].lower() in COMMAND_SCRIPTS:
            rest = words[i + 1 :]
            return ("command", rest[0], rest[1:]) if rest else None
    return None


def has_option(args: list[str], option: str) -> bool:
    """Whether args give option, anywhere before a "--", in any order.

    argparse accepts an unambiguous prefix (--app for --apply), so one is
    accepted here too; the shortest is taken to be four characters.
    """
    args = args[: args.index("--")] if "--" in args else args
    return any(len(a) >= 4 and option.startswith(a) for a in args if a.startswith("--"))


def matches(kind: str, cmdline: str) -> bool:
    """Whether a process command line is one of the kinds above."""
    found = yt2drive_command(cmdline)
    if not found:
        return False
    how, command, args = found
    if kind == ANY_SUPERVISOR:
        return command == "queue"
    if not has_option(args, "--apply"):
        return False
    if kind == WORKER:
        return command == "sync"
    if kind == SUPERVISOR:
        return command == "queue"
    if kind == QUEUE_WORKER:
        return (
            command == "sync"
            and how == "module"
            and all(has_option(args, o) for o in QUEUE_JOB_OPTIONS)
        )
    raise ValueError(f"unknown process kind {kind!r}")


def manifest_paths() -> list[Path]:
    """Only the configured manifests: never a glob over *.json, which also
    matches credentials.json and every token-<profile>.json."""
    from yt2drive.tools.audit import default_manifests

    return [STATE_DIR / n for n in dict.fromkeys(default_manifests()) if (STATE_DIR / n).exists()]


PGREP_MISSING = "not shown: needs pgrep (macOS, Linux), which this system does not have"


def can_list_processes() -> bool:
    return shutil.which("pgrep") is not None


def pgrep(pattern: str) -> list[str]:
    """pgrep -f for this user's processes only (where users have a uid)."""
    if hasattr(os, "getuid"):
        return ["pgrep", "-u", str(os.getuid()), "-f", pattern]
    return ["pgrep", "-f", pattern]


def processes() -> list[tuple[str, str]]:
    """(pid, command line) of this user's processes that mention yt2drive.

    Raises OSError when pgrep or ps cannot be run.
    """
    pids = subprocess.run(
        pgrep("yt2drive"), capture_output=True, text=True, errors="replace"
    ).stdout.split()
    if not pids:
        return []
    listing = subprocess.run(
        ["ps", "-ww", "-o", "pid=,command=", "-p", ",".join(pids)],
        capture_output=True,
        text=True,
        errors="replace",
    ).stdout
    found = []
    for line in listing.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if pid.isdigit() and pid != str(os.getpid()):
            found.append((pid, cmd.strip()))
    return found


def find(kind: str) -> tuple[str, str] | None:
    """(pid, command line) of a process of this kind, or None.

    Raises OSError when processes cannot be listed.
    """
    return next(((pid, cmd) for pid, cmd in processes() if matches(kind, cmd)), None)


def running(kind: str) -> str | None:
    """Return the pid of a process of this kind, or None."""
    try:
        found = find(kind)
    except OSError:
        return None
    return found[0] if found else None


def current_manifest() -> str:
    """Which manifest the running worker is writing to ("" if not named)."""
    try:
        found = find(WORKER)
    except OSError:
        return ""
    if not found:
        return ""
    m = re.search(r"--manifest(?:\s+|=)(\S+)", found[1])
    return m.group(1) if m else ""


def log_position(log_path: Path) -> str:
    """Latest [n/total] marker from a run log."""
    if not log_path.exists():
        return ""
    try:
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-40000:]
        hits = re.findall(r"^\[(\d+)/(\d+)\]", tail, re.M)
        if not hits:
            return ""
        cur, total = hits[-1]
        pct = 100 * int(cur) / int(total)
        return f"{cur}/{total} ({pct:.0f}%)"
    except OSError:
        return ""


def run_logs() -> list[Path]:
    """Queue logs in the state directory, plus /tmp/queue*.log owned by this user.

    /tmp is shared, so a file there written by another user is ignored.
    Where files have no owner uid (Windows), /tmp is not searched.
    """
    found = list((STATE_DIR / "logs").glob("*.log"))
    if not hasattr(os, "getuid"):
        return found
    uid = os.getuid()
    for p in Path("/tmp").glob("queue*.log"):
        try:
            if p.stat().st_uid == uid:
                found.append(p)
        except OSError:
            pass
    return found


def summarise(path: Path) -> dict:
    try:
        d = read_data(path)
    except ManifestError:
        return {}
    counts = Counter(str(v.get("status", "?")) for v in d.get("entries", {}).values())
    total = d.get("entry_count", 0)
    return {
        "total": total if isinstance(total, int) else len(d.get("entries", {})),
        "counts": counts,
        "updated": str(d.get("updated_at", ""))[11:19],
    }


def snapshot() -> None:
    print("=" * 74)
    print(
        f"youtube-playlist-to-google-drive-transcripts status   {datetime.now():%Y-%m-%d %H:%M:%S}"
    )
    print("=" * 74)

    worker = running(WORKER)
    supervisor = running(SUPERVISOR)
    queued = bool(worker) and bool(running(QUEUE_WORKER))
    active = current_manifest()
    locks = lock.held_locks()
    if worker and not active:
        labels = [h.get("label", "") for h in locks if str(h.get("label", "")).endswith(".json")]
        active = labels[0] if len(labels) == 1 else ""

    print("\nPROCESSES")
    if not can_list_processes():
        print(f"  {PGREP_MISSING}")
    else:
        print(f"  worker      {'running  ' + (active or '') if worker else 'NOT RUNNING'}")
        if supervisor or queued or not worker:
            print(f"  supervisor  {'running' if supervisor else 'NOT RUNNING'}")
        else:
            print("  supervisor  none (a single sync run, not a queue)")
        if queued and not supervisor:
            print("    ^ the current job will finish, but nothing will start after it")
        if not worker and not supervisor:
            print("    ^ everything has stopped")
    if locks:
        print("\nFOLDER LOCKS")
        for h in locks:
            print(f"  pid {h['pid']:<7} {h.get('label') or '?':24s} since {h.get('started', '?')}")

    manifests = manifest_paths()
    if manifests:
        print("\nMANIFESTS")
        grand_ok = grand_seen = 0
        for p in manifests:
            s = summarise(p)
            if not s:
                continue
            c = s["counts"]
            ok = c.get("completed", 0)
            grand_ok += ok
            grand_seen += s["total"]
            mark = " <-- active" if p.name == active else ""
            pct = 100 * ok / s["total"] if s["total"] else 0
            print(
                f"  {p.stem:14s} {s['total']:5d} seen   {ok:5d} ok ({pct:4.1f}%)"
                f"   last {s['updated']}{mark}"
            )
            detail = [f"{k}={v}" for k, v in sorted(c.items()) if k != "completed"]
            if detail:
                print(f"                 {'  '.join(detail)}")
        print(f"  {'TOTAL':14s} {grand_seen:5d} seen   {grand_ok:5d} documents")

    # Use the most recently written log rather than a fixed name: a
    # restarted queue usually writes to a new file.
    logs = sorted(run_logs(), key=lambda p: p.stat().st_mtime, reverse=True)
    for log in logs:
        pos = log_position(log)
        if pos:
            age = (time.time() - log.stat().st_mtime) / 60
            stale = f"   (log idle {age:.0f} min)" if age > 10 else ""
            print(f"\nCURRENT JOB   {pos}   [{log.name}]{stale}")
            break
    print()


@plog.handles_ctrl_c("yt2drive status")
def main() -> int:
    ap = args_mod.command_parser("Show progress across runs.", __doc__)
    ap.add_argument("--watch", action="store_true", help="refresh until Ctrl-C")
    ap.add_argument(
        "--interval",
        type=config_mod.positive_int,
        default=60,
        help="seconds between refreshes, 1 or more (60)",
    )
    args = ap.parse_args()

    if not args.watch:
        snapshot()
        return EXIT_OK

    try:
        while True:
            print("\033[2J\033[H", end="")  # clear screen
            snapshot()
            print(f"refreshing every {args.interval}s — Ctrl-C to stop")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        # 130, as for any command stopped with Ctrl-C.
        print("\nstopped watching (runs are unaffected)")
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    raise SystemExit(main())
