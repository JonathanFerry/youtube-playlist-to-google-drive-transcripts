"""Retry policy for Google API errors."""

from __future__ import annotations

import errno
import io
import json
import socket
import ssl
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import pytest

from yt2drive.pipeline import resilience


class Retry(unittest.TestCase):
    """Drive's per-user rate limits arrive as 403 and must be retried."""

    def http(self, status, reason):
        import httplib2
        from googleapiclient.errors import HttpError

        body = {
            "error": {
                "code": status,
                "message": "x",
                "errors": [{"domain": "usageLimits", "reason": reason, "message": "x"}],
            }
        }
        return HttpError(httplib2.Response({"status": status}), json.dumps(body).encode())

    def calls(self, exc):
        from yt2drive.pipeline import resilience

        n = []

        def fail():
            n.append(1)
            raise exc

        with patch.object(resilience.time, "sleep"), redirect_stdout(io.StringIO()):
            try:
                resilience.with_retry(fail)
            except Exception as raised:
                return len(n), raised
        self.fail("no error raised")

    def test_403_rate_limits_are_retried(self):
        from yt2drive.pipeline import resilience

        for reason in (
            "userRateLimitExceeded",
            "rateLimitExceeded",
            "dailyLimitExceeded",
            "quotaExceeded",
        ):
            with self.subTest(reason):
                n, raised = self.calls(self.http(403, reason))
                self.assertEqual(n, resilience.MAX_ATTEMPTS)
                self.assertIsInstance(raised, resilience.QuotaExhausted)

    def test_403_forbidden_is_not_retried(self):
        from googleapiclient.errors import HttpError

        n, raised = self.calls(self.http(403, "insufficientFilePermissions"))
        self.assertEqual(n, 1)
        self.assertIsInstance(raised, HttpError)


def _http(status):
    import httplib2
    from googleapiclient.errors import HttpError

    return HttpError(httplib2.Response({"status": status}), b'{"error":{"message":"x"}}')


def test_transient_statuses():
    from yt2drive.pipeline.resilience import is_transient

    assert is_transient(_http(429))
    assert not is_transient(_http(404))


def test_circuit_breaker():
    from yt2drive.pipeline.resilience import CircuitBreaker

    b = CircuitBreaker(consecutive_limit=3, total_limit=10)
    for _ in range(20):
        b.record_success()
    assert not b.tripped
    for i in range(3):
        b.record_failure(f"err{i}")
    assert b.tripped


def test_a_success_resets_the_consecutive_count():
    from yt2drive.pipeline.resilience import CircuitBreaker

    b = CircuitBreaker(consecutive_limit=3, total_limit=10)
    b.record_failure("a")
    b.record_failure("b")
    b.record_success()
    b.record_failure("c")
    assert not b.tripped


def test_the_breaker_says_whether_only_per_video_failures_tripped_it():
    from yt2drive.pipeline.resilience import CircuitBreaker

    b = CircuitBreaker(consecutive_limit=3, total_limit=10)
    for _ in range(3):
        b.record_failure("premiere", per_video=True)
    assert b.tripped and b.per_video_only

    b = CircuitBreaker(consecutive_limit=3, total_limit=10)
    b.record_failure("drive", per_video=False)
    b.record_failure("premiere", per_video=True)
    b.record_failure("premiere", per_video=True)
    assert b.tripped and not b.per_video_only

    # A systemic failure before the last success is not part of the streak.
    b = CircuitBreaker(consecutive_limit=3, total_limit=10)
    b.record_failure("drive")
    b.record_success()
    for _ in range(3):
        b.record_failure("premiere", per_video=True)
    assert b.tripped and b.per_video_only

    # The total ceiling looks at the whole run.
    b = CircuitBreaker(consecutive_limit=3, total_limit=4)
    b.record_failure("drive")
    for _ in range(3):
        b.record_success()
        b.record_failure("premiere", per_video=True)
    assert b.tripped and not b.per_video_only


def test_a_full_drive_raises_quota_exhausted_at_once(monkeypatch):
    import pytest

    from tests.fakes import FakeHttpError
    from yt2drive.pipeline import resilience

    monkeypatch.setattr(resilience.time, "sleep", lambda s: None)
    calls = []

    def full():
        calls.append(1)
        raise FakeHttpError(
            403, "The user's Drive storage quota has been exceeded.", "storageQuotaExceeded"
        )

    with pytest.raises(resilience.QuotaExhausted, match="storage is full"):
        resilience.with_retry(full)
    assert len(calls) == 1
    assert resilience.is_storage_full(FakeHttpError(403, "x", "storageQuotaExceeded"))
    assert not resilience.is_storage_full(FakeHttpError(403, "x", "insufficientPermissions"))
    assert resilience.is_temporary(resilience.QuotaExhausted("full"))


def test_exhausted_429_raises_quota_exhausted(monkeypatch):
    import pytest

    from yt2drive.pipeline import resilience

    monkeypatch.setattr(resilience, "MAX_ATTEMPTS", 2)
    monkeypatch.setattr(resilience.time, "sleep", lambda s: None)
    calls = []

    def always_429():
        calls.append(1)
        raise _http(429)

    with pytest.raises(resilience.QuotaExhausted):
        resilience.with_retry(always_429)
    assert len(calls) == 2


def test_permanent_errors_are_not_retried(monkeypatch):
    import pytest
    from googleapiclient.errors import HttpError

    from yt2drive.pipeline import resilience

    monkeypatch.setattr(resilience.time, "sleep", lambda s: None)
    calls = []

    def always_404():
        calls.append(1)
        raise _http(404)

    with pytest.raises(HttpError):
        resilience.with_retry(always_404)
    assert len(calls) == 1


def test_fake_errors_take_the_real_retry_path(monkeypatch, capsys):
    from tests.fakes import FakeHttpError
    from yt2drive.pipeline import resilience

    monkeypatch.setattr(resilience.time, "sleep", lambda s: None)
    outcomes = [FakeHttpError(503, "backend error"), "ok"]

    def flaky():
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    assert resilience.with_retry(flaky, label="test") == "ok"
    assert "retry 1/" in capsys.readouterr().out
    assert not resilience.is_transient(FakeHttpError(404, "File not found"))


def _network_errors():
    import socket
    import ssl

    import httplib2
    from google.auth.exceptions import TransportError

    return [
        ConnectionResetError(54, "Connection reset by peer"),
        ConnectionAbortedError("aborted"),
        TimeoutError("timed out"),
        socket.timeout("timed out"),
        socket.gaierror(8, "nodename nor servname provided"),
        ssl.SSLError("record layer failure"),
        httplib2.ServerNotFoundError("Unable to find the server"),
        TransportError("connection failed"),
    ]


def test_network_errors_are_retried(monkeypatch):
    from yt2drive.pipeline import resilience

    monkeypatch.setattr(resilience.time, "sleep", lambda s: None)
    for exc in _network_errors():
        outcomes = [exc, "ok"]

        def flaky():
            result = outcomes.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        assert resilience.with_retry(flaky, label="x") == "ok", type(exc).__name__


def test_lasting_network_error_is_raised_after_the_retries(monkeypatch):
    import pytest

    from yt2drive.pipeline import resilience

    monkeypatch.setattr(resilience.time, "sleep", lambda s: None)
    calls = []

    def down():
        calls.append(1)
        raise ConnectionResetError(54, "reset")

    with pytest.raises(ConnectionResetError):
        resilience.with_retry(down)
    assert len(calls) == resilience.MAX_ATTEMPTS


def test_local_and_certificate_errors_are_not_retried():
    import ssl

    from yt2drive.pipeline.resilience import is_transient

    assert not is_transient(FileNotFoundError("x"))
    assert not is_transient(PermissionError("x"))
    assert not is_transient(ssl.SSLCertVerificationError("bad certificate"))
    assert not is_transient(ValueError("x"))


NETWORK_OS_ERRORS = {
    # A plain OSError, as httplib2 and googleapiclient pass it on.
    "ENETUNREACH": OSError(errno.ENETUNREACH, "Network is unreachable"),
    "EHOSTUNREACH": OSError(errno.EHOSTUNREACH, "No route to host"),
    "ENETDOWN": OSError(errno.ENETDOWN, "Network is down"),
    "EADDRNOTAVAIL": OSError(errno.EADDRNOTAVAIL, "Can't assign requested address"),
    "ECONNRESET": ConnectionResetError(errno.ECONNRESET, "reset"),
    "ECONNREFUSED": ConnectionRefusedError(errno.ECONNREFUSED, "refused"),
    "ETIMEDOUT": TimeoutError(errno.ETIMEDOUT, "timed out"),
    "DNS": socket.gaierror(8, "nodename nor servname provided"),
    "TLS": ssl.SSLEOFError(8, "EOF occurred in violation of protocol"),
}


@pytest.mark.parametrize("exc", NETWORK_OS_ERRORS.values(), ids=NETWORK_OS_ERRORS.keys())
def test_network_os_errors_are_retried_by_drive_calls_and_token_refresh(exc, monkeypatch):
    from yt2drive.pipeline import auth

    monkeypatch.setattr(resilience.time, "sleep", lambda s: None)

    assert resilience.is_network_error(exc)
    assert resilience.is_transient(exc)
    assert resilience.is_temporary(exc)
    assert auth._transient(exc)  # the same rule for the token refresh
    calls = []

    def down():
        calls.append(1)
        raise exc

    with pytest.raises(type(exc)):
        resilience.with_retry(down)
    assert len(calls) == resilience.MAX_ATTEMPTS


def test_drive_and_token_refresh_classify_errors_alike():
    from yt2drive.pipeline import auth

    for exc in (
        *NETWORK_OS_ERRORS.values(),
        FileNotFoundError("x"),
        PermissionError("x"),
        ssl.SSLCertVerificationError("bad certificate"),
    ):
        assert auth._transient(exc) == resilience.is_network_error(exc), exc


def test_list_docs_survives_a_reset(monkeypatch):
    from tests.fakes import FakeDrive
    from yt2drive.pipeline import resilience
    from yt2drive.pipeline.drive import list_docs

    monkeypatch.setattr(resilience.time, "sleep", lambda s: None)
    d = FakeDrive()
    d.add("a.txt", "x")
    d.faults = {"list": [ConnectionResetError(54, "reset")]}
    assert len(list_docs(d, "F")) == 1


def test_the_breaker_says_why_it_tripped():
    from yt2drive.pipeline.resilience import CircuitBreaker

    b = CircuitBreaker(consecutive_limit=2)
    b.record_failure("premiere", per_video=True)
    b.record_failure("premiere", per_video=True)
    assert "each about its own video" in b.reason and "systemic" not in b.reason
    b = CircuitBreaker(consecutive_limit=2)
    b.record_failure("drive")
    b.record_failure("premiere", per_video=True)
    assert "looks systemic" in b.reason


def test_stops_on_outage_turns_only_temporary_failures_into_exit_2(capsys):
    import errno

    import pytest

    from tests.fakes import FakeHttpError
    from yt2drive.pipeline.resilience import STORAGE_FULL, QuotaExhausted, stops_on_outage

    def tool(exc):
        def main():
            raise exc

        return stops_on_outage("yt2drive demo")(main)

    for exc in (
        FakeHttpError(503, "backend error"),
        FakeHttpError(429, "slow down"),
        OSError(errno.ENETUNREACH, "Network is unreachable"),
        TimeoutError("timed out"),
        QuotaExhausted(STORAGE_FULL),
    ):
        assert tool(exc)() == 2
        err = capsys.readouterr().err
        assert err.startswith("yt2drive demo: stopped: ") and err.count("\n") == 1, err
    assert "storage is full" in err
    # Not temporary, and not about a folder or file: raised as before.
    for exc in (
        FakeHttpError(400, "Invalid query"),
        FakeHttpError(401, "Invalid Credentials"),
        PermissionError(errno.EACCES, "denied"),
        ValueError("a bug"),
    ):
        with pytest.raises(type(exc)):
            tool(exc)()
    assert stops_on_outage("x")(lambda: 4)() == 4


def test_stops_on_outage_names_a_missing_or_forbidden_folder_in_one_line(capsys):
    import pytest

    from tests.fakes import FakeHttpError
    from yt2drive.pipeline.resilience import stops_on_outage

    def tool(exc):
        def main():
            raise exc

        return stops_on_outage("yt2drive demo")(main)

    missing = FakeHttpError(404, "File not found: NOSUCHFOLDER99.", "notFound")
    denied = FakeHttpError(
        403,
        "The user does not have sufficient permissions for this file.",
        "insufficientFilePermissions",
    )
    denied.uri = (
        "https://www.googleapis.com/drive/v3/files?q=%27FOLDERDENIED1%27+in+parents"
        "+and+trashed+%3D+false&fields=files%28id%29"
    )
    assert tool(missing)() == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1, err
    assert err.startswith("yt2drive demo: the Drive folder or file NOSUCHFOLDER99 was not found")
    assert "check the ID" in err
    assert tool(denied)() == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1, err
    assert err.startswith("yt2drive demo: no permission for the Drive folder or file FOLDERDENIED1")
    assert "share it with the signed-in account" in err
    # A 403 rate limit is still temporary (exit 2), and a full Drive is
    # not a permission problem (with_retry turns it into QuotaExhausted).
    limited = FakeHttpError(403, "Rate Limit Exceeded", "userRateLimitExceeded")
    assert tool(limited)() == 2
    assert "stopped:" in capsys.readouterr().err
    full = FakeHttpError(403, "The Drive storage quota has been exceeded.", "storageQuotaExceeded")
    with pytest.raises(FakeHttpError):
        tool(full)()


def test_target_id_reads_the_request_then_the_message():
    from tests.fakes import FakeHttpError
    from yt2drive.pipeline.resilience import target_id

    def error(uri="", message="Not Found"):
        exc = FakeHttpError(404, message)
        exc.uri = uri or None
        return exc

    base = "https://www.googleapis.com/drive/v3/files"
    assert target_id(error(f"{base}/1AbCdEfGhIjK?fields=name")) == "1AbCdEfGhIjK"
    assert target_id(error(f"{base}/1AbCdEfGhIjK/export?mimeType=text%2Fplain")) == "1AbCdEfGhIjK"
    assert target_id(error("https://docs.googleapis.com/v1/documents/DOCid_12345:batchUpdate")) == (
        "DOCid_12345"
    )
    assert target_id(error(f"{base}?q=%27FOLDER0001%27+in+parents")) == "FOLDER0001"
    assert target_id(error(message="File not found: 1XyZ-abc_987.")) == "1XyZ-abc_987"
    assert target_id(error(f"{base}?pageSize=10")) == ""


@pytest.mark.parametrize(
    "body", [b"<html>Forbidden</html>", b"\xff\xfe", b"[]", b'{"error": "forbidden"}', b""]
)
def test_an_error_page_without_a_reason_is_judged_by_its_status(body, monkeypatch):
    # A proxy or an outage page is not Drive's JSON. Reading it must not
    # raise an error of its own, nor turn a plain 403 into a rate limit.
    import httplib2
    from googleapiclient.errors import HttpError

    monkeypatch.setattr(resilience.time, "sleep", lambda _: None)
    for status, attempts in ((403, 1), (503, resilience.MAX_ATTEMPTS)):
        error = HttpError(httplib2.Response({"status": status}), body)
        calls = []

        def fail(calls=calls, error=error):
            calls.append(1)
            raise error

        with pytest.raises(HttpError) as raised:
            resilience.with_retry(fail)
        assert raised.value is error
        assert len(calls) == attempts
