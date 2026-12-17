"""
config.py - load and validate config.toml.

A configuration mistake must stop the run before any credential is
chosen or any file is written. A quoted "false" is a string, not a
boolean, and a broken file is not an empty one, so both are errors
rather than something to guess around.
"""

from __future__ import annotations

import argparse
import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from yt2drive.pipeline import paths

CONFIG_PATH = paths.CONFIG_DIR / "config.toml"

FORMATS = ("txt", "md", "gdoc")
MAX_RATE_PER_MINUTE = 600

# A Drive folder ID is the string after /folders/ in the folder's URL.
# It ends up in Drive queries and in the lock file name, so it is checked.
FOLDER_ID = re.compile(r"[A-Za-z0-9_-]{10,}")
# A YouTube URL. yt-dlp would read anything starting with "-" as an option.
PLAYLIST_URL = re.compile(
    r"https?://((www|m|music)\.)?(youtube\.com|youtube-nocookie\.com|youtu\.be)/\S*"
)
# An account profile names a token file (token-<profile>.json).
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def non_negative_int(value: str) -> int:
    """argparse type for a count where 0 means "no limit"."""
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number: {value!r}") from None
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {n}")
    return n


def folder_id_problem(value: str) -> str:
    if FOLDER_ID.fullmatch(value):
        return ""
    return (
        f"folder_id {value!r} is not a Drive folder ID "
        "(the string after /folders/ in the folder URL)"
    )


def playlist_url_problem(value: str) -> str:
    if PLAYLIST_URL.fullmatch(value):
        return ""
    return f"playlist_url {value!r} is not a YouTube URL (https://www.youtube.com/...)"


def account_problem(value: str) -> str:
    if PROFILE_NAME.fullmatch(value):
        return ""
    return (
        f"account {value!r} is not a profile name "
        "(letters, digits, '.', '_' and '-'; it names a token file)"
    )


def file_format_problem(value: str) -> str:
    if value in FORMATS:
        return ""
    return f'file_format is "{value}"; expected "txt", "md" or "gdoc"'


@dataclass
class Config:
    playlist_url: str
    cookies_from_browser: str
    folder_id: str
    file_format: str
    account: str
    delete_removed: bool
    sync_renames: bool
    rate_limit_per_minute: int
    # Optional: the Google account email this profile must be signed in
    # as. When set, a run refuses to write if the token belongs to anyone
    # else. A profile name alone cannot prove which account it holds.
    account_email: str = ""


def _fail(msg: str):
    raise SystemExit(f"config.toml: {msg}")


def _str(table: dict, key: str, where: str, default: str = "") -> str:
    value = table.get(key, default)
    if not isinstance(value, str):
        _fail(f"{where}.{key} must be a string, got {value!r}")
    return value.strip()


def _bool(table: dict, key: str, where: str, default: bool) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        _fail(f"{where}.{key} must be true or false (unquoted), got {value!r}")
    return value


def _table(raw: dict, key: str) -> dict:
    value = raw.get(key, {})
    if not isinstance(value, dict):
        _fail(f"[{key}] must be a table")
    return value


def read_toml(path: Path) -> dict:
    """Parse a TOML file, or stop with a message naming the problem."""
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(f"{path.name} is not valid TOML: {exc}") from None


def parse(raw: dict) -> Config:
    """Validate an already-parsed config table."""
    auth = _table(raw, "auth")
    src = _table(raw, "source")
    dst = _table(raw, "destination")
    beh = _table(raw, "behaviour")

    rate = beh.get("rate_limit_per_minute", 20)
    if isinstance(rate, bool) or not isinstance(rate, int) or not 1 <= rate <= MAX_RATE_PER_MINUTE:
        _fail(
            f"behaviour.rate_limit_per_minute must be a whole number from 1 "
            f"to {MAX_RATE_PER_MINUTE}, got {rate!r}"
        )

    cfg = Config(
        playlist_url=_str(src, "playlist_url", "source"),
        cookies_from_browser=_str(src, "cookies_from_browser", "source"),
        folder_id=_str(dst, "folder_id", "destination"),
        file_format=_str(dst, "file_format", "destination", "txt").lower(),
        account=_str(auth, "account", "auth", "default") or "default",
        account_email=_str(auth, "email", "auth").lower(),
        delete_removed=_bool(beh, "delete_removed", "behaviour", False),
        sync_renames=_bool(beh, "sync_renames", "behaviour", True),
        rate_limit_per_minute=rate,
    )
    return validate(cfg)


def validate(cfg: Config) -> Config:
    if not cfg.playlist_url:
        _fail("source.playlist_url is empty")
    if not cfg.folder_id:
        _fail("destination.folder_id is empty")
    for problem in (playlist_url_problem(cfg.playlist_url), folder_id_problem(cfg.folder_id)):
        if problem:
            _fail(problem)
    if cfg.file_format not in FORMATS:
        _fail(f'destination.file_format is "{cfg.file_format}"; expected "txt", "md" or "gdoc"')
    if cfg.delete_removed:
        # Not supported: a video pulled from YouTube makes its transcript
        # the only surviving copy.
        _fail(
            "behaviour.delete_removed = true is not supported; "
            "removed videos always keep their transcripts"
        )
    return cfg


def load(path: Path = CONFIG_PATH, **overrides) -> Config:
    """Load config.toml, then apply explicit overrides (for queue jobs).

    Overrides never touch the file on disk: a job's settings live only in
    the process that runs it. None means "not given"; for account_email,
    "" is given and turns the account check off. auth.email belongs to the
    configured account, so an override naming another account without an
    email of its own runs with no email check.
    """
    if not path.exists():
        raise SystemExit(f"Missing {path}\nCopy config.example.toml to that path and edit it.")
    cfg = parse(read_toml(path))
    given: dict[str, Any] = {
        k: v.strip() if isinstance(v, str) else v
        for k, v in overrides.items()
        if v is not None and (v != "" or k == "account_email")
    }
    if given.get("account", cfg.account) != cfg.account and "account_email" not in given:
        given["account_email"] = ""
    if given:
        cfg = validate(replace(cfg, **given))
    return cfg
