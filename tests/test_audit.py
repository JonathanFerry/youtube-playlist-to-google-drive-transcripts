"""Report classification of videos that were not captured."""

from __future__ import annotations

import pytest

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


def http_note(status: int, message: str, reason: str = "") -> str:
    """The note sync records for a Google API error: str() of the HttpError, cut to 200."""
    import json

    import httplib2
    from googleapiclient.errors import HttpError

    error = {"code": status, "message": message}
    if reason:
        error["errors"] = [{"reason": reason, "message": message}]
    exc = HttpError(
        httplib2.Response({"status": status}),
        json.dumps({"error": error}).encode(),
        uri="https://www.googleapis.com/upload/drive/v3/files?alt=json",
    )
    return str(exc)[:200]


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        # Google API errors are classified by their HTTP status.
        (
            {"status": "failed", "note": http_note(503, "Service Unavailable")},
            ("Google server error (HTTP 503)", True),
        ),
        (
            {"status": "failed", "note": http_note(500, "Backend Error: removed upstream")},
            ("Google server error (HTTP 500)", True),
        ),
        (
            {"status": "failed", "note": http_note(429, "Too Many Requests")},
            ("rate limited by Google (HTTP 429)", True),
        ),
        (
            {
                "status": "failed",
                "note": http_note(
                    403,
                    "The user's Drive storage quota has been exceeded.",
                    "storageQuotaExceeded",
                ),
            },
            ("Drive storage full", True),
        ),
        (
            {"status": "failed", "note": http_note(404, "File not found: deleted folder")},
            ("Google API error (HTTP 404)", True),
        ),
        # yt-dlp failures recorded by sync.
        (
            {
                "status": "failed",
                "note": "caption fetch failed: ERROR: [youtube] x: Unable to download "
                "webpage: <urlopen error timed out>",
            },
            ("caption download failed", True),
        ),
        (
            {"status": "failed", "note": "caption fetch failed: both tracks failed"},
            ("caption download failed", True),
        ),
        (
            {"status": "failed", "note": "caption fetch failed: requires a PO Token for subs"},
            ("needs a PO token (YouTube anti-bot)", False),
        ),
        (
            {
                "status": "failed",
                "note": "caption fetch failed: Sign in to confirm your age to watch",
            },
            ("age-restricted", True),
        ),
        (
            {
                "status": "failed",
                "note": "caption fetch failed: Sign in to confirm you’re not a bot",
            },
            ("sign-in required", True),
        ),
        (
            {"status": "failed", "note": "rate limited: YouTube is throttling caption requests"},
            ("rate limited by YouTube", True),
        ),
        # Words that only contain a keyword are not that keyword.
        (
            {"status": "failed", "note": "storage message: the webpage and the page were both"},
            ("error: storage message: the webpage and the page were both", True),
        ),
        # Unavailable videos carry the reason fetch recorded.
        ({"status": "unavailable", "note": "age-restricted"}, ("age-restricted", True)),
        ({"status": "unavailable", "note": "region-blocked"}, ("region-blocked", False)),
        ({"status": "unavailable", "note": "members only"}, ("members only", False)),
        (
            {"status": "unavailable", "note": "ERROR: Video unavailable. This video is gone"},
            ("deleted or removed", False),
        ),
        ({"status": "unavailable", "note": "something new"}, ("unavailable: something new", False)),
        # The rest of the statuses.
        ({"status": "completed"}, ("captured", True)),
        ({"status": "format_pending", "note": "x"}, ("formatting pending", True)),
        (
            {"status": "no_captions", "note": "no English caption track"},
            ("no captions on YouTube", False),
        ),
        (
            {"status": "unavailable", "title": "[Deleted video]", "note": "age-restricted"},
            ("deleted or removed", False),
        ),
        (
            {"status": "failed", "note": "document missing from Drive; queued for reprocessing"},
            ("file missing from Drive; queued again", True),
        ),
        (
            {
                "status": "failed",
                "note": "2 files already created for this video; review the folder",
            },
            ("several files for one video; needs review", True),
        ),
        ({"status": "odd", "note": "n"}, ("odd: n", False)),
    ],
)
def test_classify(entry, expected):
    assert audit.classify({"title": "Real title", **entry}) == expected


def test_a_title_that_mentions_private_video_is_not_a_placeholder():
    entry = {
        "status": "unavailable",
        "title": "Why [private video] links fail",
        "note": "members only",
    }
    assert audit.classify(entry) == ("members only", False)


def write_manifest(path, entries):
    import json

    path.write_text(json.dumps({"folder_id": "F", "entries": entries}), encoding="utf-8")


def report(tmp_path, monkeypatch, capsys, *args):
    import sys

    monkeypatch.setattr(audit, "STATE_DIR", tmp_path)
    monkeypatch.setattr(audit, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["audit", *args])
    assert audit.main() == 0
    return capsys.readouterr()


def entry(vid, status, note="", seen="2026-12-02", title=None):
    return {
        "video_id": vid,
        "status": status,
        "title": title or f"Video {vid}",
        "note": note,
        "drive_file_id": f"file-{vid}" if status == "completed" else "",
        "last_seen_in_playlist": seen,
    }


def test_report_counts_reasons_and_marks_recoverable(tmp_path, monkeypatch, capsys):
    write_manifest(
        tmp_path / "manifest.json",
        {
            "a": entry("a", "completed"),
            "b": entry("b", "failed", http_note(503, "Service Unavailable")),
            "c": entry("c", "unavailable", "private video"),
            "d": entry("d", "completed", seen="2026-12-01"),
        },
    )
    (tmp_path / "jobs.toml").write_text(
        '[[job]]\nname = "Talks"\nfolder_id = "G"\nplaylist_url = "p"\n', encoding="utf-8"
    )
    write_manifest(tmp_path / "talks.json", {"e": entry("e", "no_captions", "none")})
    out = report(tmp_path, monkeypatch, capsys).out

    assert "**2 transcripts captured from 5 videos (40.0%).**" in out
    assert "| manifest | 4 | 2 | 50.0% | 1 |" in out
    assert "| talks | 1 | 0 | 0.0% | 0 |" in out
    assert "| Google server error (HTTP 503) | 1 | yes |" in out
    assert "| private video | 1 | no |" in out
    assert "| no captions on YouTube | 1 | no |" in out
    assert "- `b` Video b — Google server error (HTTP 503) **[recoverable]**" in out
    assert "- `c` Video c — private video\n" in out


def test_report_lists_a_sample_unless_full_and_writes_a_file(tmp_path, monkeypatch, capsys):
    write_manifest(
        tmp_path / "one.json",
        {f"v{i:02d}": entry(f"v{i:02d}", "no_captions") for i in range(45)},
    )
    out = report(tmp_path, monkeypatch, capsys, "--manifest", "one.json").out
    assert out.count("— no captions on YouTube") == 40
    assert "...and 5 more (use --full to list all)" in out

    target = tmp_path / "report.md"
    out = report(
        tmp_path, monkeypatch, capsys, "--manifest", "one.json", "--full", "-o", str(target)
    ).out
    assert out.startswith(f"wrote {target}")
    text = target.read_text(encoding="utf-8")
    assert text.count("— no captions on YouTube") == 45
    assert "more (use --full" not in text


def test_report_skips_what_is_not_a_manifest(tmp_path, monkeypatch, capsys):
    (tmp_path / "list.json").write_text("[1, 2]", encoding="utf-8")
    write_manifest(tmp_path / "empty.json", {})
    result = report(
        tmp_path, monkeypatch, capsys, "--manifest", "list.json", "--manifest", "empty.json"
    )
    assert "list.json: not a manifest" in result.err
    assert "**0 transcripts captured from 0 videos (0.0%).**" in result.out
    assert audit.retained("absent") == 0


def test_report_file_is_utf8_whatever_the_locale(tmp_path, monkeypatch, capsys):
    from tests.support import legacy_locale

    write_manifest(
        tmp_path / "one.json", {"a": entry("a", "no_captions", title="日本語のタイトル")}
    )
    target = tmp_path / "report.md"
    with legacy_locale():
        report(tmp_path, monkeypatch, capsys, "--manifest", "one.json", "-o", str(target))
    assert "日本語のタイトル" in target.read_text(encoding="utf-8")
