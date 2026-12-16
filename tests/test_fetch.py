"""yt-dlp output classification and playlist listing."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace as NS
from unittest.mock import patch

from tests.support import (
    A,
    real_captions,
    real_playlist,
)
from yt2drive.pipeline import fetch


class Captions(unittest.TestCase):
    """Only a statement about the video is 'unavailable'."""

    def run_ytdlp(self, stderr, code=1):
        proc = NS(stdout="", returncode=code, stderr=stderr)
        with patch.object(fetch.subprocess, "run", return_value=proc):
            return fetch.captions(A)

    def test_url_is_never_read_as_an_option(self):
        listing = NS(stdout=f"{A}\tOne\nNA\tBroken\n../x\tBad\n", returncode=0, stderr="")
        with (
            patch.object(fetch.subprocess, "run", return_value=listing) as call,
            redirect_stdout(io.StringIO()),
        ):
            videos = fetch.playlist("--exec=x")
        self.assertEqual(call.call_args[0][0][-2:], ["--", "--exec=x"])
        self.assertEqual(videos, [fetch.Video(A, "One")])
        proc = NS(stdout="", returncode=0, stderr="")
        with (
            patch.object(fetch.subprocess, "run", return_value=proc) as call,
            self.assertRaises(fetch.NoCaptions),
        ):
            fetch.captions(A)
        self.assertEqual(call.call_args[0][0][-2], "--")

    def test_classification(self):
        cases = {
            "ERROR: [youtube] x: Video unavailable. This video has been removed": fetch.Unavailable,
            "ERROR: [youtube] x: Private video. Sign in if you've been granted access": fetch.Unavailable,
            "ERROR: [youtube] x: Sign in to confirm your age": fetch.Unavailable,
            "ERROR: unable to download video data: HTTP Error 429: Too Many Requests": fetch.RateLimited,
            "ERROR: [youtube] x: Sign in to confirm you're not a bot.": fetch.RateLimited,
            "ERROR: [youtube] x: Sign in to confirm you\u2019re not a bot.": fetch.RateLimited,
            "ERROR: <urlopen error [Errno 8] nodename nor servname provided>": fetch.FetchFailed,
            "ERROR: connection timed out": fetch.FetchFailed,
            "": fetch.FetchFailed,
        }
        for stderr, kind in cases.items():
            with self.subTest(stderr), self.assertRaises(kind):
                self.run_ytdlp(stderr)

    def test_success_without_a_track_is_no_captions(self):
        with self.assertRaises(fetch.NoCaptions):
            self.run_ytdlp("", code=0)

    def test_timeout_is_a_failure(self):
        with patch.object(
            fetch.subprocess, "run", side_effect=fetch.subprocess.TimeoutExpired("yt-dlp", 1)
        ):
            with self.assertRaises(fetch.FetchFailed):
                fetch.captions(A)
            with self.assertRaises(fetch.PlaylistIncomplete):
                fetch.playlist("p")


class FetchFailures(unittest.TestCase):
    """Failures that say nothing about the video."""

    def test_partial_playlist_is_incomplete(self):
        proc = NS(stdout=f"{A}\tTitle\n", returncode=1, stderr="playlist page failed")
        # setUp normally replaces playlist. Use the real function saved at import.
        with patch.object(fetch.subprocess, "run", return_value=proc):
            with self.assertRaises((fetch.Unavailable, RuntimeError)):
                real_playlist("sample")

    def test_network_failure_is_not_unavailable(self):
        proc = NS(stdout="", returncode=1, stderr="ERROR: connection timed out")
        with patch.object(fetch.subprocess, "run", return_value=proc):
            try:
                real_captions(A)
            except (fetch.Unavailable, fetch.NoCaptions) as exc:
                self.fail(f"systemic failure classified as {type(exc).__name__}")
            except (RuntimeError, OSError, fetch.RateLimited):
                return
        self.fail("missing network error")


def test_repeated_playlist_entries_are_dropped():
    vids, repeats = fetch.unique(
        [
            fetch.Video("a", "A"),
            fetch.Video("b", "B"),
            fetch.Video("a", "A again"),
            fetch.Video("c", "C"),
        ]
    )
    assert [v.video_id for v in vids] == ["a", "b", "c"]
    assert repeats == 1
    assert vids[0].title == "A"


def test_missing_ytdlp_stops_with_install_instructions(monkeypatch):
    import pytest

    monkeypatch.setenv("PATH", "/nonexistent")
    for call in (
        lambda: real_playlist("https://www.youtube.com/playlist?list=PLx"),
        lambda: real_captions(A),
    ):
        with pytest.raises(SystemExit) as stop:
            call()
        assert "yt-dlp was not found" in str(stop.value.code)
        assert "pipx install yt-dlp" in str(stop.value.code)


def _listing(stderr, code=1):
    import pytest

    proc = NS(stdout="", returncode=code, stderr=stderr)
    with patch.object(fetch.subprocess, "run", return_value=proc):
        with pytest.raises(Exception) as raised:
            real_playlist("https://www.youtube.com/playlist?list=PLx")
    return raised.value


def test_empty_listing_is_classified_by_its_cause():
    throttled = _listing("ERROR: [youtube:tab] PLx: HTTP Error 429: Too Many Requests")
    assert isinstance(throttled, fetch.RateLimited)
    offline = _listing("ERROR: [youtube:tab] PLx: Unable to download webpage: timed out")
    assert isinstance(offline, fetch.FetchFailed)
    assert "timed out" in str(offline)
    missing = _listing("ERROR: [youtube:tab] PLx: The playlist does not exist.")
    assert isinstance(missing, fetch.Unavailable)
    assert "Check the URL" in str(missing)
    assert isinstance(_listing("", code=0), fetch.Unavailable)


FAKE_YTDLP = """#!/bin/sh
# Stand-in for yt-dlp: a two-video playlist, and en-orig plus en caption files.
for last; do :; done
case "$*" in
  *--flat-playlist*) printf 'aaaaaaaaaaa\\tFirst\\nbbbbbbbbbbb\\tSecond\\n' ;;
  *)
    while [ "$1" != "-o" ]; do shift; done
    out=$(echo "$2" | sed "s/%(id)s/${last##*=}/")
    printf 'WEBVTT\\n\\n00:00:00.000 --> 00:00:01.000\\norig\\n' > "$out.en-orig.vtt"
    printf 'WEBVTT\\n\\n00:00:00.000 --> 00:00:01.000\\nmanual\\n' > "$out.en.vtt"
    ;;
esac
"""


def test_real_commands_against_a_stand_in_ytdlp(tmp_path, monkeypatch):
    import os
    import stat

    script = tmp_path / "yt-dlp"
    script.write_text(FAKE_YTDLP)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin")
    assert fetch.ytdlp_path() == str(script)
    videos = real_playlist("https://www.youtube.com/playlist?list=PLx")
    assert videos == [fetch.Video("aaaaaaaaaaa", "First"), fetch.Video("bbbbbbbbbbb", "Second")]
    assert "manual" in real_captions("aaaaaaaaaaa")  # the en track wins over en-orig
