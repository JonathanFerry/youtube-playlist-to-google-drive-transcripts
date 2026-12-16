"""Retry policy for Google API errors."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch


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
        from pipeline import resilience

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
        from pipeline import resilience

        for reason in ("userRateLimitExceeded", "rateLimitExceeded"):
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
    from pipeline.resilience import is_transient

    assert is_transient(_http(429))
    assert not is_transient(_http(404))


def test_circuit_breaker():
    from pipeline.resilience import CircuitBreaker

    b = CircuitBreaker(consecutive_limit=3, total_limit=10)
    for _ in range(20):
        b.record_success()
    assert not b.tripped
    for i in range(3):
        b.record_failure(f"err{i}")
    assert b.tripped


def test_a_success_resets_the_consecutive_count():
    from pipeline.resilience import CircuitBreaker

    b = CircuitBreaker(consecutive_limit=3, total_limit=10)
    b.record_failure("a")
    b.record_failure("b")
    b.record_success()
    b.record_failure("c")
    assert not b.tripped


def test_exhausted_429_raises_quota_exhausted(monkeypatch):
    import pytest

    from pipeline import resilience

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

    from pipeline import resilience

    monkeypatch.setattr(resilience.time, "sleep", lambda s: None)
    calls = []

    def always_404():
        calls.append(1)
        raise _http(404)

    with pytest.raises(HttpError):
        resilience.with_retry(always_404)
    assert len(calls) == 1


def test_fake_errors_take_the_real_retry_path(monkeypatch, capsys):
    from pipeline import resilience
    from tests.fakes import FakeHttpError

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
