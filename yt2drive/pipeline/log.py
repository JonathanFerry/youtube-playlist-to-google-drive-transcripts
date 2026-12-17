"""
log.py - console logging for the pipeline.

Messages go to standard output exactly as they are written, one line
each, so run logs keep their format (tools.status reads the [n/total]
progress lines). The default level is INFO; --verbose adds DEBUG lines
and --quiet keeps only warnings and errors.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

LOGGER_NAME = "yt2drive"


class _StdoutHandler(logging.Handler):
    """Write to whatever sys.stdout is at the time, and flush each line."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            sys.stdout.write(self.format(record) + "\n")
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
    it cannot write, instead of failing. UTF-8 streams are left alone.
    """
    for stream in streams or (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if encoding == "utf8" or not hasattr(stream, "reconfigure"):
            continue
        try:
            if windows:
                stream.reconfigure(encoding="utf-8", errors="replace")
            elif stream.errors == "strict":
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


def configure(verbose: bool = False, quiet: bool = False) -> None:
    get().setLevel(logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO)


def child_flags(args: argparse.Namespace) -> list[str]:
    """The same verbosity flag, for a child process."""
    if getattr(args, "verbose", False):
        return ["--verbose"]
    if getattr(args, "quiet", False):
        return ["--quiet"]
    return []


_install()
