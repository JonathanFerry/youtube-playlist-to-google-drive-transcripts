"""
yt2drive - one command for the pipeline and its tools.

    yt2drive sync [--apply ...]       same as: python run.py ...
    yt2drive queue [--apply ...]      same as: python run_queue.py ...
    yt2drive <tool> [...]             same as: python -m tools.<tool> ...

Each subcommand passes its arguments unchanged to the existing entry
point, so flags and exit codes are the same either way.
"""

from __future__ import annotations

import importlib
import sys

COMMANDS = {
    "sync": ("run", "process one playlist"),
    "queue": ("run_queue", "process the playlists in jobs.toml in series"),
    "bootstrap": ("tools.bootstrap", "record transcripts already in a folder"),
    "check-auth": ("tools.check_auth", "verify the account and the folder"),
    "status": ("tools.status", "progress across runs"),
    "watchdog": ("tools.watchdog", "alert when a run breaks"),
    "audit": ("tools.audit", "what was captured, and why the rest was not"),
    "dedupe": ("tools.dedupe", "move verified duplicate copies to Trash"),
    "dedupe-all": ("tools.dedupe_all", "dedupe every job in jobs.toml"),
    "export": ("tools.export", "copy transcripts to a local folder"),
    "rename-to-titles": ("tools.rename_to_titles", "name files from their header title"),
    "normalize-typography": ("tools.normalize_typography", "restyle Google Docs"),
    "convert-to-markdown": ("tools.convert_to_markdown", "turn tracked .txt files into .md"),
}


def version() -> str:
    try:
        from importlib.metadata import version as dist_version

        return dist_version("youtube-playlist-to-google-drive-transcripts")
    except Exception:
        return "unknown (not installed)"


def usage() -> str:
    width = max(map(len, COMMANDS))
    lines = ["usage: yt2drive <command> [args]   (yt2drive <command> --help for details)", ""]
    lines += [f"  {name:<{width}}  {help_}" for name, (_, help_) in COMMANDS.items()]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help"):
        print(usage())
        return 0
    if argv[0] == "--version":
        print(f"yt2drive {version()}")
        return 0
    name, rest = argv[0], argv[1:]
    if name not in COMMANDS:
        print(f"yt2drive: unknown command {name!r}\n\n{usage()}", file=sys.stderr)
        return 2
    module = importlib.import_module(COMMANDS[name][0])
    saved_argv = sys.argv
    sys.argv = [f"yt2drive {name}", *rest]
    try:
        result = module.main()
    except SystemExit as exc:
        return exit_status(exc.code)
    finally:
        sys.argv = saved_argv
    return int(result or 0)


def exit_status(code) -> int:
    """The exit status for SystemExit(code), printing a message code as Python does."""
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    print(code, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
