"""
log.py - console logging for the pipeline.

Messages go to standard output exactly as they are written, one line
each, so run logs keep their format (tools.status reads the [n/total]
progress lines). The default level is INFO; --verbose adds DEBUG lines
and --quiet keeps only warnings and errors.
"""

from __future__ import annotations

import argparse
import functools
import logging
import os
import sys
from collections.abc import Callable

LOGGER_NAME = "yt2drive"
# Error handlers that never raise on a character the stream cannot encode.
REPLACING = ("replace", "backslashreplace", "namereplace", "xmlcharrefreplace", "ignore")


class _StdoutHandler(logging.Handler):
    """Write to whatever sys.stdout is at the time, and flush each line."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record) + "\n"
            try:
                sys.stdout.write(line)
            except UnicodeEncodeError:
                # A stream swapped in after utf8_output ran, that still
                # cannot hold the title: write what it can.
                encoding = getattr(sys.stdout, "encoding", None) or "ascii"
                sys.stdout.write(line.encode(encoding, "replace").decode(encoding))
            sys.stdout.flush()
        except Exception:
            self.handleError(record)


def get(name: str = "") -> logging.Logger:
    return logging.getLogger(f"{LOGGER_NAME}.{name}" if name else LOGGER_NAME)


def utf8_output(streams=None, windows: bool = os.name == "nt") -> None:
    """Keep non-ASCII titles from crashing output that cannot hold them.

    Windows writes to a file or pipe in the ANSI code page (cp1252 and
    the like), which cannot hold most video titles, so there redirected
    output is switched to UTF-8; the console is UTF-8 already. Elsewhere
    a stream that is not UTF-8 keeps its encoding and only replaces what
    it cannot write, instead of failing (whether it was strict or used
    surrogateescape). UTF-8 streams are left alone.
    """
    for stream in streams or (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if encoding == "utf8" or not hasattr(stream, "reconfigure"):
            continue
        try:
            if windows:
                stream.reconfigure(encoding="utf-8", errors="replace")
            elif stream.errors not in REPLACING:
                # strict raises on a character the encoding lacks, and so
                # does surrogateescape (stdout's default when PYTHONUTF8=0
                # under the C or POSIX locale) on any real non-ASCII text.
                stream.reconfigure(errors="replace")
        except (ValueError, OSError):
            pass


def _install() -> None:
    utf8_output()
    root = get()
    if not any(isinstance(h, _StdoutHandler) for h in root.handlers):
        handler = _StdoutHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    root.propagate = False


def add_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-v", "--verbose", action="store_true", help="also show debug detail")
    group.add_argument("-q", "--quiet", action="store_true", help="show only warnings and errors")


def exit_help(doc: str | None) -> str:
    """The "Exit status:" section at the end of a module docstring, for --help."""
    return "exit status:\n" + (doc or "").split("Exit status:\n", 1)[-1].rstrip()


def configure(verbose: bool = False, quiet: bool = False) -> None:
    get().setLevel(logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO)


# Exit status after Ctrl-C: 128 + SIGINT, as shells report it.
EXIT_INTERRUPTED = 130


def interrupted(command: str, detail: str = "") -> int:
    """Report Ctrl-C in one line, with no traceback; returns EXIT_INTERRUPTED.

    Called once the interrupted work has unwound, so locks are released
    and temporary files removed by then.
    """
    try:
        print(
            f"\n{command}: interrupted (Ctrl-C).{' ' + detail if detail else ''}", file=sys.stderr
        )
        sys.stderr.flush()
    except (OSError, ValueError):  # stderr closed or gone
        pass
    return EXIT_INTERRUPTED


def handles_ctrl_c(command: str) -> Callable[[Callable[[], int]], Callable[[], int]]:
    """Make a command's main() report Ctrl-C in one line and return 130.

    For the tools, so `python -m tools.<tool>` and `python -m
    yt2drive.tools.<tool>` behave as `yt2drive <tool>` does.
    """

    def decorate(main: Callable[[], int]) -> Callable[[], int]:
        @functools.wraps(main)
        def run() -> int:
            try:
                return main()
            except KeyboardInterrupt:
                return interrupted(command)

        return run

    return decorate


def child_flags(args: argparse.Namespace) -> list[str]:
    """The same verbosity flag, for a child process."""
    if getattr(args, "verbose", False):
        return ["--verbose"]
    if getattr(args, "quiet", False):
        return ["--quiet"]
    return []


_install()
