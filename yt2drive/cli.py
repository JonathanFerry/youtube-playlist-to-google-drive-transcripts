"""
yt2drive - one command for the pipeline and its tools.

    yt2drive sync [--apply ...]       same as: python -m yt2drive.sync ...
    yt2drive queue [--apply ...]      same as: python -m yt2drive.queue ...
    yt2drive <tool> [...]             same as: python -m yt2drive.tools.<tool> ...

Each subcommand passes its arguments unchanged to that module's main(),
so flags and exit codes are the same either way. Without an install (a
source checkout), python -m yt2drive <command> is the same command.
"""

from __future__ import annotations

import importlib
import sys

from yt2drive.pipeline.exits import EXIT_OK, EXIT_START

COMMANDS = {
    "sync": ("yt2drive.sync", "process one playlist"),
    "queue": ("yt2drive.queue", "process the playlists in jobs.toml in series"),
    "bootstrap": ("yt2drive.tools.bootstrap", "record transcripts already in a folder"),
    "check-auth": ("yt2drive.tools.check_auth", "verify the account and the folder"),
    "status": ("yt2drive.tools.status", "progress across runs"),
    "watchdog": ("yt2drive.tools.watchdog", "alert when a run breaks"),
    "audit": ("yt2drive.tools.audit", "what was captured, and why the rest was not"),
    "dedupe": ("yt2drive.tools.dedupe", "move verified duplicate copies to Trash"),
    "dedupe-all": ("yt2drive.tools.dedupe_all", "dedupe every job in jobs.toml"),
    "export": ("yt2drive.tools.export", "copy transcripts to a local folder"),
    "rename-to-titles": ("yt2drive.tools.rename_to_titles", "name files from their header title"),
    "normalize-typography": ("yt2drive.tools.normalize_typography", "restyle Google Docs"),
    "convert-to-markdown": (
        "yt2drive.tools.convert_to_markdown",
        "turn tracked .txt files into Markdown",
    ),
    "refresh": ("yt2drive.tools.refresh", "make finished transcripts again, in place"),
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
        return EXIT_OK
    if argv[0] == "--version":
        print(f"yt2drive {version()}")
        return EXIT_OK
    name, rest = argv[0], argv[1:]
    if name not in COMMANDS:
        # 1, like any bad command line: 2 means "try again later".
        print(f"yt2drive: unknown command {name!r}\n\n{usage()}", file=sys.stderr)
        return EXIT_START
    saved_argv = sys.argv
    sys.argv = [f"yt2drive {name}", *rest]
    try:
        module = importlib.import_module(COMMANDS[name][0])
        result = module.main()
    except SystemExit as exc:
        return exit_status(exc.code)
    except KeyboardInterrupt:
        # Cleanup (folder locks, temporary files) ran as the stack unwound.
        from yt2drive.pipeline.log import interrupted

        return interrupted(f"yt2drive {name}")
    finally:
        sys.argv = saved_argv
    return int(result or 0)


def exit_status(code) -> int:
    """The exit status for SystemExit(code), printing a message code as Python does."""
    if code is None:
        return EXIT_OK
    if isinstance(code, int):
        return code
    print(code, file=sys.stderr)
    return EXIT_START


if __name__ == "__main__":
    raise SystemExit(main())
