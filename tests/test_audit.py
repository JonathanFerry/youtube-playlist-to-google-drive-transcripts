"""Report classification of videos that were not captured."""

from __future__ import annotations

from yt2drive.tools import audit


def test_private_title_beats_sign_in_note():
    reason, recoverable = audit.classify(
        {
            "status": "unavailable",
            "title": "[Private video]",
            "note": "Please sign in. Use --cookies-from-browser",
        }
    )
    assert (reason, recoverable) == ("private video", False)


def test_rate_limit_is_recoverable():
    reason, recoverable = audit.classify(
        {"status": "unavailable", "title": "Real Title", "note": "rate limited: throttling"}
    )
    assert (reason, recoverable) == ("rate limited by YouTube", True)
