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


def _install() -> None:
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
