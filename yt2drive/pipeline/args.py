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
