"""
args.py - the command-line parser every yt2drive command uses.

A bad command line (an unknown option, a missing or malformed value)
exits 1, as any set-up problem does, with argparse's usage message.
argparse's own default is 2, which yt2drive's exit codes keep for "try
again later": a scheduler that retries on 2 would retry a typo for ever.
"""

from __future__ import annotations

import argparse
import sys
from typing import NoReturn

from yt2drive.pipeline.exits import EXIT_START


class ArgumentParser(argparse.ArgumentParser):
    """argparse.ArgumentParser, exiting 1 instead of 2 on a usage error."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_START, f"{self.prog}: error: {message}\n")


def command_parser(description: str, doc: str | None) -> ArgumentParser:
    """The parser for one yt2drive command: what it does, then its exit status.

    doc is the command module's docstring; its "Exit status:" section is
    shown at the end of --help, so every command lists its codes the same
    way.
    """
    return ArgumentParser(
        description=description,
        epilog=exit_help(doc),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )


def exit_help(doc: str | None) -> str:
    """The "Exit status:" section at the end of a module docstring, for --help."""
    return "exit status:\n" + (doc or "").split("Exit status:\n", 1)[-1].rstrip()
