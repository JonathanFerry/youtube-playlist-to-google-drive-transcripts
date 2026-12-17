"""
auth.py - Google OAuth for Drive and Docs.

Runs the installed-app flow once, caches the refresh token in the config
directory (pipeline/paths.py), and reuses it silently thereafter. Delete
the token file to force re-consent.

Neither credentials.json nor token.json should ever enter a git repo.
"""

from __future__ import annotations

import json
import os
import sys
import time
import tomllib
from pathlib import Path

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline import log as plog
from yt2drive.pipeline import paths
from yt2drive.pipeline.resilience import is_network_error, with_retry

log = plog.get("auth")

# drive covers metadata reads too, so drive.metadata.readonly is not asked
# for. Saved tokens refresh with the scopes recorded in them (see below).
SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
]

# Credentials, tokens and config.toml live in the config directory
# (see pipeline/paths.py), not in the code checkout.
BASE_DIR = paths.CONFIG_DIR
CREDENTIALS_PATH = BASE_DIR / "credentials.json"

# One token per named profile, so switching which Google account the tool
# acts as is a config change rather than deleting a file and re-authorising.
# Tokens for every profile persist, so switching back does not re-prompt.
_TOKEN_PATH = BASE_DIR / "token.json"  # legacy, still honoured
_profile: str | None = None


def _auth_config() -> dict:
    """The [auth] table of config.toml, or {} when there is no config.toml.

    Read directly rather than through pipeline.config, because tools that
    never call config.load() must still act as the configured account.
    """
    path = BASE_DIR / "config.toml"
    if not path.exists():
        return {}
    # A config file that exists but cannot be read is an error, not an
    # absent setting: falling back to "default" would pick a different
    # account's token without saying so.
    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(f"config.toml is not valid TOML: {exc}") from None
    table = raw.get("auth", {})
    if not isinstance(table, dict):
        raise SystemExit(f"config.toml: auth must be a table, got {table!r}")
    return table


def _profile_from_config() -> str:
    """auth.account from config.toml, or "default"."""
    account = _auth_config().get("account", "default")
    if not isinstance(account, str):
        raise SystemExit(f"config.toml: auth.account must be a string, got {account!r}")
    return account.strip() or "default"


def configured_email() -> str:
    """auth.email from config.toml, lowercased, or "" when it is not set."""
    email = _auth_config().get("email", "")
    if not isinstance(email, str):
        raise SystemExit(f"config.toml: auth.email must be a string, got {email!r}")
    return email.strip().lower()


PROFILE_NAME = config_mod.PROFILE_NAME


def set_profile(name: str) -> None:
    """Override the configured profile (queue jobs pass one explicitly)."""
    global _profile
    name = (name or "default").strip() or "default"
    if not PROFILE_NAME.fullmatch(name):
        raise SystemExit(f"invalid account profile name {name!r}")
    _profile = name


def signed_in_email(drive) -> str:
    """The email of the account the current token belongs to."""
    about = with_retry(
        lambda: drive.about().get(fields="user(emailAddress)").execute(), label="about"
    )
    return about.get("user", {}).get("emailAddress", "").lower()


def expected_email(account: str | None, account_email: str | None) -> str:
    """The email a command acting as account must be signed in as, or "".

    An explicit account_email wins (an empty one turns the check off).
    Otherwise the configured auth.email applies when the command acts as
    the configured profile, as it does for sync runs and queue jobs.
    """
    if account_email is not None:
        return account_email.strip().lower()
    if not account or account.strip() == _profile_from_config():
        return configured_email()
    return ""


def wrong_account(drive, account: str, expected: str) -> str:
    """Why the signed-in account must not be used, or "" when it may."""
    if not expected:
        return ""
    who = signed_in_email(drive)
    if who == expected:
        return ""
    return (
        f"REFUSING: profile '{account}' is signed in as {who or 'unknown'}, "
        f"but this run expects {expected}."
    )


def add_account_arguments(parser) -> None:
    """--account and --account-email, for tools that write to Drive."""
    parser.add_argument("--account", help="account profile to act as (default: config.toml)")
    parser.add_argument(
        "--account-email",
        help="refuse to run unless signed in as this email "
        "(default: auth.email in config.toml, for the configured profile)",
    )


def refuse_wrong_account(drive, account: str | None, account_email: str | None) -> str:
    """Why a command must not act as the signed-in account, or "" when it may.

    The same check sync and dedupe make: the expected email is
    account_email when given, else auth.email for the configured profile.
    """
    return wrong_account(drive, active_profile(), expected_email(account, account_email))


def active_profile() -> str:
    global _profile
    if _profile is None:
        _profile = _profile_from_config()
    return _profile


def token_path() -> Path:
    name = active_profile()
    if name == "default":
        return _TOKEN_PATH
    return BASE_DIR / f"token-{name}.json"


# A token refresh that fails on the network is retried, then the run stops
# with exit 2 (try again later). Only a token Google rejects needs a new
# sign-in, and that opens a browser only in an interactive terminal.
REFRESH_ATTEMPTS = 4
REFRESH_DELAY = 5.0  # seconds, doubled after each failed attempt
NO_BROWSER_ENV = "YT2DRIVE_NO_BROWSER"
EXIT_NETWORK = 2  # sync's "stopped early" status: the next run retries
EXIT_SIGN_IN = 1  # sync's "could not start" status


def can_prompt() -> bool:
    """Whether a browser sign-in may be started: a terminal on stdin and stdout."""
    if os.environ.get(NO_BROWSER_ENV, "").strip() not in ("", "0"):
        return False
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):  # stdin closed or replaced
        return False


def _transient(exc: Exception) -> bool:
    """A network failure, or a token-endpoint error Google marks as retryable."""
    if isinstance(exc, RefreshError):
        return bool(getattr(exc, "retryable", False))
    return is_network_error(exc)


def _refresh(creds) -> None:
    """Refresh creds, retrying network failures; exit 2 when they persist."""
    delay = REFRESH_DELAY
    for attempt in range(1, REFRESH_ATTEMPTS + 1):
        try:
            creds.refresh(Request())
            return
        except (RefreshError, TransportError, OSError) as exc:
            if not _transient(exc):
                raise
            if attempt == REFRESH_ATTEMPTS:
                log.error(
                    f"Could not refresh the Google token for profile '{active_profile()}' "
                    f"after {attempt} attempts: {exc}\n"
                    "This looks like a network problem, not a sign-in problem. "
                    "Nothing was changed; run again later."
                )
                raise SystemExit(EXIT_NETWORK) from None
            log.warning(
                f"Token refresh failed ({exc}); retrying in {delay:.0f}s "
                f"({attempt}/{REFRESH_ATTEMPTS})."
            )
            time.sleep(delay)
            delay *= 2


def get_credentials() -> Credentials:
    """Return valid credentials, running the consent flow only if needed."""
    creds = None

    tp = token_path()
    if tp.exists():
        # Scopes come from the token file itself, so a token granted an
        # earlier scope set refreshes exactly as it was granted.
        try:
            # A token that is JSON but not an object ([], null, "x") would
            # fail inside google-auth with an AttributeError.
            if not isinstance(json.loads(tp.read_text(encoding="utf-8")), dict):
                raise ValueError("not a JSON object")
            creds = Credentials.from_authorized_user_file(str(tp))
        except ValueError as exc:  # not JSON, not UTF-8, not an object, or fields missing
            raise SystemExit(
                f"The saved Google token for profile '{active_profile()}' cannot be read: "
                f"{exc}\n  {tp}\n"
                "Delete that file, then sign in again from a terminal: `yt2drive check-auth` "
                "(`python -m tools.check_auth` in a code checkout) for the configured "
                "profile, or a `yt2drive sync` run for another."
            ) from None

    if creds and creds.valid:
        return creds

    reason = "no saved token"
    if creds and creds.expired and creds.refresh_token:
        try:
            _refresh(creds)
        except RefreshError as exc:
            # Revoked, expired or otherwise rejected by Google.
            reason = f"the saved token was rejected ({exc})"
        else:
            try:
                _write_token(tp, creds)
            except OSError as exc:
                log.warning(f"Could not save the refreshed token to {tp}: {exc}")
            return creds
    elif creds:
        reason = "the saved token cannot be refreshed"

    if not CREDENTIALS_PATH.exists():
        raise SystemExit(
            f"Missing {CREDENTIALS_PATH}\n"
            "Download the Desktop app OAuth client JSON from Google Cloud "
            "Console and save it there."
        )

    if not can_prompt():
        log.error(
            f"Profile '{active_profile()}' needs a new Google sign-in: {reason}.\n"
            "Not opening a browser because this is not an interactive terminal"
            + (f" ({NO_BROWSER_ENV} is set)" if os.environ.get(NO_BROWSER_ENV) else "")
            + ".\nSign in from a terminal with `yt2drive check-auth` "
            "(`python -m tools.check_auth` in a code checkout), then run again."
        )
        raise SystemExit(EXIT_SIGN_IN)

    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
    log.info(
        f"Authorising profile '{active_profile()}': {reason}. Sign in as the intended account."
    )
    creds = flow.run_local_server(port=0)
    _write_token(tp, creds)
    return creds


def _write_token(path: Path, creds) -> None:
    """Write a token readable by this user only, from the moment it exists."""
    paths.ensure_dir(path.parent, private=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(creds.to_json())
    os.chmod(path, 0o600)


def drive_service():
    return build("drive", "v3", credentials=get_credentials(), cache_discovery=False)


def docs_service():
    return build("docs", "v1", credentials=get_credentials(), cache_discovery=False)
