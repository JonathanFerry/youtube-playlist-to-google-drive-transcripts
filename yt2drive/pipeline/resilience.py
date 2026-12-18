"""
resilience.py - retry, backoff, and a circuit breaker.

Transient errors (rate limits, 5xx, dropped connections, timeouts) are
retried with backoff; permanent ones are raised at once. The circuit breaker stops a run when
failures look systemic, such as exhausted quota, so the manifest stays
accurate for resuming instead of filling with failed entries.
"""

from __future__ import annotations

import functools
import json
import random
import re
import ssl
import sys
import time
from collections.abc import Callable
from urllib.parse import parse_qs, unquote, urlsplit

import httplib2
from google.auth.exceptions import GoogleAuthError, TransportError
from googleapiclient.errors import HttpError

from yt2drive.pipeline import log as plog
from yt2drive.pipeline.exits import EXIT_START, EXIT_STOPPED

log = plog.get("resilience")

# Worth retrying: rate limits and transient server faults.
TRANSIENT_STATUS = {429, 500, 502, 503, 504}
# Drive reports its rate limits and quotas as 403 (or 429) with one of
# these reasons: per user, per project, or the project's daily quota.
# Any other 403 (no permission, for example) is permanent.
RATE_LIMIT_REASONS = {
    "ratelimitexceeded",
    "userratelimitexceeded",
    "dailylimitexceeded",
    "quotaexceeded",
}

# Network failures that say nothing about the request itself. Any OSError
# counts: the Google client passes on a plain OSError (ENETUNREACH,
# EHOSTUNREACH, ENETDOWN) as it is, not as a ConnectionError, and DNS
# failures (socket.gaierror), timeouts and resets are OSErrors too.
NETWORK_ERRORS = (OSError, httplib2.ServerNotFoundError, TransportError)
# OSErrors that will not go away on a retry: a bad certificate (an
# ssl.SSLError), and local file errors, which are not about the network.
PERMANENT_NETWORK_ERRORS = (
    ssl.SSLCertVerificationError,
    FileNotFoundError,
    FileExistsError,
    PermissionError,
    IsADirectoryError,
    NotADirectoryError,
)

# A full Drive: no upload will work until space is freed, so the run stops
# (exit 2) rather than failing every video in turn.
STORAGE_FULL_REASONS = {"storagequotaexceeded"}
STORAGE_FULL = (
    "the Drive account's storage is full (storageQuotaExceeded); free some "
    "space or use another account, then run again"
)

MAX_ATTEMPTS = 5
BASE_DELAY = 2.0
MAX_DELAY = 64.0


class QuotaExhausted(Exception):
    """Retries exhausted on a rate-limit error, or Drive storage is full.

    The run should stop.
    """


# What a failed Google API call can raise once with_retry gives up: an API
# error, exhausted quota, a sign-in error or a network failure. Anything
# else (a TypeError, a KeyError) is a bug and is not caught as one of these.
API_ERRORS = (HttpError, QuotaExhausted, GoogleAuthError, *NETWORK_ERRORS)


def _status_of(exc: Exception) -> int | None:
    if isinstance(exc, HttpError):
        return getattr(exc.resp, "status", None)
    return None


def _reasons(exc: HttpError) -> set[str]:
    """The machine-readable reasons in an API error body, lowercased."""
    try:
        err = json.loads(exc.content.decode("utf-8")).get("error", {})
    except (ValueError, AttributeError, UnicodeDecodeError):
        return set()
    if not isinstance(err, dict):
        return set()
    items = (err.get("errors") or []) + (err.get("details") or [])
    return {str(i.get("reason", "")).replace("_", "").lower() for i in items if isinstance(i, dict)}


def is_rate_limit(exc: Exception) -> bool:
    status = _status_of(exc)
    if status == 429:
        return True
    return status == 403 and bool(_reasons(exc) & RATE_LIMIT_REASONS)


def is_storage_full(exc: Exception) -> bool:
    """Drive refused a write because the account's storage is full."""
    return _status_of(exc) == 403 and bool(_reasons(exc) & STORAGE_FULL_REASONS)


def is_not_found(exc: Exception) -> bool:
    """A 404: the file or folder does not exist, or this account cannot see it."""
    return _status_of(exc) == 404


# A Drive or Docs ID in a request: files/<id>, documents/<id>:batchUpdate,
# or '<id>' in parents in a listing's query. Drive's own messages name it
# too ("File not found: <id>.").
_ID = r"[A-Za-z0-9_-]{10,}"
_ID_IN_PATH = re.compile(rf"/(?:files|documents)/({_ID})")
_ID_IN_QUERY = re.compile(rf"'({_ID})' in parents")
_ID_IN_MESSAGE = re.compile(rf"\b(?:file|folder)(?: not found)?:? ({_ID})", re.IGNORECASE)


def target_id(exc: HttpError) -> str:
    """The ID of the folder or file a failed request was about, or ""."""
    uri = getattr(exc, "uri", None) or ""
    parts = urlsplit(uri)
    found = _ID_IN_PATH.search(unquote(parts.path))
    if not found:
        query = " ".join(parse_qs(parts.query).get("q", []))
        found = _ID_IN_QUERY.search(query)
    if not found:
        found = _ID_IN_MESSAGE.search(str(getattr(exc, "reason", "") or ""))
    return found.group(1) if found else ""


def not_usable(exc: BaseException) -> str:
    """Why a folder or file cannot be used, for a 404 or a missing permission; else "".

    A 403 for a rate limit or a full Drive is not this: those are temporary.
    """
    if not isinstance(exc, HttpError) or is_temporary(exc) or is_storage_full(exc):
        return ""
    status = _status_of(exc)
    if status not in (403, 404):
        return ""
    found = target_id(exc)
    what = f"the Drive folder or file {found}" if found else "a Drive folder or file"
    said = " ".join(str(getattr(exc, "reason", "") or "").split())[:100]
    said = f": {said}" if said else ""
    if status == 404:
        return (
            f"{what} was not found (HTTP 404{said}); check the ID, and that it "
            "is shared with the signed-in account"
        )
    return (
        f"no permission for {what} (HTTP 403{said}); share it with the "
        "signed-in account, or set auth.account to a profile that has access"
    )


def is_network_error(exc: BaseException) -> bool:
    """A failure to reach Google that a later attempt may not meet.

    The one rule for Drive and Docs calls (with_retry) and for the token
    refresh (auth.py), so the two cannot disagree.
    """
    return isinstance(exc, NETWORK_ERRORS) and not isinstance(exc, PERMANENT_NETWORK_ERRORS)


def is_transient(exc: Exception) -> bool:
    return _status_of(exc) in TRANSIENT_STATUS or is_rate_limit(exc) or is_network_error(exc)


def is_temporary(exc: BaseException) -> bool:
    """A failure that retrying later may fix: what with_retry gives up on.

    Exhausted quota or rate limits, a 5xx, a dropped connection or a
    timeout. A 404, a 403 for missing permission or a bad certificate is
    not temporary.
    """
    if isinstance(exc, QuotaExhausted):
        return True
    return isinstance(exc, Exception) and is_transient(exc)


def with_retry(fn, *args, label: str = "", **kwargs):
    """Call fn, retrying transient failures with exponential backoff.

    Jitter is added so that concurrent retries do not resynchronise into
    a thundering herd against the same quota window.
    """
    last: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            # Anything not transient is re-raised below.
            last = exc
            if is_storage_full(exc):
                raise QuotaExhausted(STORAGE_FULL) from exc
            if not is_transient(exc):
                raise
            if attempt == MAX_ATTEMPTS:
                break
            delay = min(BASE_DELAY * (2 ** (attempt - 1)), MAX_DELAY)
            delay += random.uniform(0, delay * 0.25)
            status = _status_of(exc)
            cause = f"HTTP {status}" if status else type(exc).__name__
            log.warning(
                f"        retry {attempt}/{MAX_ATTEMPTS - 1} after {delay:.0f}s "
                f"({cause}{' ' + label if label else ''})"
            )
            time.sleep(delay)

    assert last is not None
    if is_rate_limit(last):
        raise QuotaExhausted(
            f"rate limited after {MAX_ATTEMPTS} attempts; stopping so the "
            f"manifest stays accurate and the run can resume"
        ) from last
    raise last


class CircuitBreaker:
    """Stop a long run when failures stop looking like bad luck.

    Consecutive failures catch a systemic break (expired credentials,
    network loss, exhausted quota); a total-failure ceiling catches a
    slow trickle that never trips the consecutive count. Videos with no
    captions, or that are private or deleted, are not failures.

    The caller says whether each failure is per-video (it belongs to that
    one video) or systemic. per_video_only is true when the failures that
    tripped the breaker were all per-video: nothing says the services
    themselves are failing.
    """

    def __init__(self, consecutive_limit: int = 5, total_limit: int = 50):
        self.consecutive_limit = consecutive_limit
        self.total_limit = total_limit
        self.consecutive = 0
        self.total = 0
        self.reason = ""
        self.per_video_only = False
        self._streak_systemic = False  # a systemic failure since the last success
        self._any_systemic = False  # a systemic failure in this run

    def record_success(self) -> None:
        self.consecutive = 0
        self._streak_systemic = False

    def record_failure(self, note: str = "", per_video: bool = False) -> None:
        self.consecutive += 1
        self.total += 1
        if not per_video:
            self._streak_systemic = self._any_systemic = True
        if self.consecutive >= self.consecutive_limit:
            self.per_video_only = not self._streak_systemic
            kind = (
                "each about its own video"
                if self.per_video_only
                else "this looks systemic rather than per-video"
            )
            self.reason = f"{self.consecutive} consecutive failures — {kind}. Last: {note[:120]}"
        elif self.total >= self.total_limit:
            self.reason = f"{self.total} total failures in this run"
            self.per_video_only = not self._any_systemic

    @property
    def tripped(self) -> bool:
        return bool(self.reason)


def stops_on_outage(command: str) -> Callable[[Callable[[], int]], Callable[[], int]]:
    """Make a Drive tool's main() answer a temporary failure in one line, exit 2.

    A Drive outage, a dropped network, a rate limit or quota that outlasts
    the retries, or a full Drive, once with_retry has given up on it: the
    same "try again later" (exit 2) that sync gives, not a traceback. A
    folder or file that was not found (404) or that the account has no
    permission for (403) is a set-up problem: one line naming its ID, exit
    1. Any other error, such as a rejected sign-in, is raised as before.
    """

    def decorate(main: Callable[[], int]) -> Callable[[], int]:
        @functools.wraps(main)
        def run() -> int:
            try:
                return main()
            except API_ERRORS as exc:
                unusable = not_usable(exc)
                if unusable:
                    print(f"{command}: {unusable}", file=sys.stderr)
                    return EXIT_START
                if not is_temporary(exc):
                    raise
                if isinstance(exc, QuotaExhausted):
                    why = str(exc)
                else:
                    status = _status_of(exc)
                    cause = f"HTTP {status}" if status else f"{type(exc).__name__}: {exc}"
                    why = (
                        f"Google could not be reached ({cause}); this looks temporary "
                        "(network or a Drive outage), run again later"
                    )
                print(f"{command}: stopped: {' '.join(why.split())}", file=sys.stderr)
                return EXIT_STOPPED

        return run

    return decorate
