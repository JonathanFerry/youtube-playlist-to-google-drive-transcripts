"""yt-dlp output classification and playlist listing."""

from __future__ import annotations

import contextlib
import io
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from tests.support import (
    A,
    real_captions,
    real_playlist,
)
from yt2drive import sync
from yt2drive.pipeline import clean, config, fetch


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
            # YouTube's soft block for a throttled session, not a fact about the video.
            "ERROR: [youtube] x: Video unavailable. This content isn't available, try again later.": fetch.RateLimited,
            "ERROR: [youtube] x: Video unavailable. This content isn\u2019t available, try again later.": fetch.RateLimited,
            "ERROR: unable to download video data: HTTP Error 503: Service Unavailable": fetch.FetchFailed,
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


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: [youtube:tab] PLx: Unable to download API page: HTTP Error 503: Service Unavailable",
        "ERROR: [youtube:tab] PLx: Unable to download webpage: HTTP Error 500: Internal Server Error",
        "ERROR: [youtube:tab] PLx: Unable to download webpage: HTTP Error 502: Bad Gateway",
        "ERROR: [youtube:tab] PLx: Unable to download webpage: HTTP Error 504: Gateway Timeout",
        "ERROR: [youtube:tab] PLx: 503 Service Unavailable",
        # A local network failure, worded by Python inside yt-dlp's message.
        "ERROR: [youtube:tab] PLx: Unable to download webpage: <urlopen error [Errno 35] Resource temporarily unavailable> (caused by URLError(OSError(35, 'Resource temporarily unavailable')))",
        "ERROR: [youtube:tab] PLx: Unable to download webpage: <urlopen error [Errno 101] Network is unreachable>",
        "ERROR: [youtube:tab] PLx: Unable to download API page: The read operation timed out",
        "ERROR: [youtube:tab] PLx: Resource temporarily unavailable",
    ],
)
def test_a_youtube_server_error_is_not_about_the_playlist(stderr):
    # "Service Unavailable" or "temporarily unavailable" must not read as
    # "this playlist is unavailable".
    failed = _listing(stderr)
    assert isinstance(failed, fetch.FetchFailed)
    assert "could not list the playlist" in str(failed)


def test_a_soft_block_on_the_playlist_is_throttling():
    blocked = _listing("ERROR: [youtube:tab] PLx: This content isn't available, try again later.")
    assert isinstance(blocked, fetch.RateLimited)


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: [youtube:tab] PLx: The playlist does not exist.",
        "ERROR: [youtube:tab] PLx: This playlist is private",
        "ERROR: [youtube:tab] PLx: The playlist is unavailable",
        "ERROR: Unsupported URL: https://example.com/",
        # A playlist message that happens to contain a number.
        "ERROR: [youtube:tab] PL503x: The playlist does not exist.",
    ],
)
def test_a_playlist_that_cannot_be_used_is_still_unavailable(stderr):
    assert isinstance(_listing(stderr), fetch.Unavailable)


FAKE_YTDLP = """#!/bin/sh
# Stand-in for yt-dlp: a two-video playlist, and en-orig plus en caption files.
for last; do :; done
case "$*" in
  *--flat-playlist*) printf 'aaaaaaaaaaa\\tFirst\\nbbbbbbbbbbb\\tSecond\\n' ;;
  *)
    while [ "$1" != "-o" ]; do shift; done
    out=$(echo "$2" | sed "s/%(id)s/${last##*=}/")
    printf 'WEBVTT\\n\\n00:00:00.000 --> 00:00:01.000\\norig\\n\\n' > "$out.en-orig.vtt"
    printf 'WEBVTT\\n\\n00:00:00.000 --> 00:00:01.000\\nmanual\\n\\n' > "$out.en.vtt"
    ;;
esac
"""


POSIX_STAND_IN = pytest.mark.skipif(
    os.name != "posix", reason="runs a stand-in yt-dlp script through its #! line"
)


@POSIX_STAND_IN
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
    assert "orig" in real_captions("aaaaaaaaaaa")  # the speech as recognised


def test_the_users_ytdlp_configuration_is_never_used(monkeypatch):
    from yt2drive.tools import bootstrap

    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        return fetch.subprocess.CompletedProcess(cmd, 1, "", "ERROR: no")

    monkeypatch.setattr(fetch.subprocess, "run", run)
    for call in (
        lambda: real_playlist("https://www.youtube.com/playlist?list=PLx"),
        lambda: real_captions("aaaaaaaaaaa"),
        lambda: bootstrap.playlist_titles("p"),
    ):
        before = len(commands)
        with contextlib.suppress(Exception):
            call()
        assert len(commands) > before
    assert all("--ignore-config" in cmd for cmd in commands)


# Stand-in for yt-dlp's caption download. It reads the video's tracks
# from tracks.json beside it ({"manual": [...], "auto": [...], "fail":
# lang}) and acts as yt-dlp does: a person's track wins over an automatic
# one of the same language, --sub-lang entries are regexes matched in
# order, --print-to-file writes the "subtitles" field (the person-written
# tracks, "NA" when there are none) before any download, and a failed
# track stops the rest.
TRACK_YTDLP = """\
import json, re, sys
from pathlib import Path

args = sys.argv[1:]
video = json.loads((Path(sys.argv[0]).parent / "tracks.json").read_text())
vid = args[-1].rsplit("=", 1)[-1]
out = args[args.index("-o") + 1].replace("%(id)s", vid)
manual, auto = video["manual"], [x for x in video["auto"] if x not in video["manual"]]
available = manual + auto
if "youtube:skip=translated_subs" not in args:
    available += video.get("translated", [])
if "--print-to-file" in args:
    i = args.index("--print-to-file")
    assert args[i + 1] == "%(subtitles)j"
    body = json.dumps({x: [{"ext": "vtt"}] for x in manual}) if manual else "NA"
    Path(args[i + 2]).write_text(body + "\\n")
    i = args.index("--print-to-file", i + 1)
    assert args[i + 1] == "%(automatic_captions.en.0.url)s"
    Path(args[i + 2]).write_text(video.get("en_url", "https://x/?kind=asr&lang=en") + "\\n")
    i = args.index("--print-to-file", i + 1)
    assert args[i + 1] == "%(duration)s"
    Path(args[i + 2]).write_text(video.get("duration", "NA") + "\\n")
wanted = []
for pattern in args[args.index("--sub-lang") + 1].split(","):
    wanted += [x for x in available if re.fullmatch(pattern, x, re.I) and x not in wanted]
for lang in wanted:
    if lang == video.get("fail"):
        error = video.get("error", "HTTP Error 429")
        sys.exit(f"ERROR: Unable to download video subtitles for 'en': {error}")
    kind = "manual" if lang in manual else "auto"
    Path(f"{out}.{lang}.vtt").write_text(
        "WEBVTT\\n\\n00:00:00.000 --> 00:00:01.000\\n"
        + video.get("text", {}).get(lang, f"{kind} {lang}") + "\\n\\n"
    )
"""

AUTO = ["en-orig", "en"]
TRACK_CASES = {
    "person en-US beats automatic en": ({"manual": ["en-US"], "auto": AUTO}, "manual en-US"),
    "person en-GB is requested and chosen": ({"manual": ["en-GB"], "auto": AUTO}, "manual en-GB"),
    "other regional English is requested": ({"manual": ["en-CA"], "auto": AUTO}, "manual en-CA"),
    "person en first": ({"manual": ["en-GB", "en", "en-US"], "auto": AUTO}, "manual en"),
    "en-US before en-GB": ({"manual": ["en-GB", "en-US"], "auto": AUTO}, "manual en-US"),
    "en-GB before other en-*": ({"manual": ["en-AU", "en-GB"], "auto": AUTO}, "manual en-GB"),
    "other en-* from A to Z": ({"manual": ["en-IE", "en-AU"], "auto": AUTO}, "manual en-AU"),
    "only automatic: en-orig": ({"manual": [], "auto": AUTO}, "auto en-orig"),
    "automatic en without en-orig": ({"manual": [], "auto": ["ar-orig", "en"]}, "auto en"),
    "translations of a person's captions are not requested": (
        {"manual": ["ar", "en"], "auto": AUTO, "translated": ["en-ar"], "fail": "en-ar"},
        "manual en",
    ),
    "automatic en refused: en-orig": ({"manual": [], "auto": AUTO, "fail": "en"}, "auto en-orig"),
    "person en-GB survives a refused en": (
        {"manual": ["en-GB"], "auto": AUTO, "fail": "en"},
        "manual en-GB",
    ),
    "a person's other language is ignored": ({"manual": ["es"], "auto": AUTO}, "auto en-orig"),
    "live captions in capitals lose to the automatic ones": (
        {"manual": ["en-x1", "en-US"], "auto": AUTO, "text": {"en-US": "LIVE CAPTIONS, TYPED."}},
        "auto en-orig",
    ),
    "so do captions that leave out many words": (
        {"manual": ["en"], "auto": AUTO, "text": {"en": "seven " * 7, "en-orig": "ten " * 10}},
        "ten ten",
    ),
    "captions without the ums are kept": (
        {"manual": ["en"], "auto": AUTO, "text": {"en": "eight " * 8, "en-orig": "ten " * 10}},
        "eight eight",
    ),
    "capitals are better than nothing": (
        {"manual": ["en"], "auto": [], "text": {"en": "LIVE CAPTIONS, TYPED."}},
        "LIVE CAPTIONS",
    ),
    "capitals in both: the person's": (
        {"manual": ["en"], "auto": ["en-orig"], "text": {"en": "TYPED LIVE", "en-orig": "HEARD"}},
        "TYPED LIVE",
    ),
}


@POSIX_STAND_IN
@pytest.mark.parametrize(("video", "want"), TRACK_CASES.values(), ids=list(TRACK_CASES.keys()))
def test_track_choice(video, want, tmp_path, monkeypatch):
    import json
    import os
    import stat
    import sys

    script = tmp_path / "yt-dlp"
    script.write_text(f"#!{sys.executable}\n" + TRACK_YTDLP)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "tracks.json").write_text(json.dumps(video))
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin")
    assert want in real_captions("aaaaaaaaaaa")


@POSIX_STAND_IN
@pytest.mark.parametrize(
    ("error", "kind"),
    [("HTTP Error 429", fetch.RateLimited), ("HTTP Error 503", fetch.FetchFailed)],
)
def test_a_human_track_that_did_not_arrive_is_retried_later(error, kind, tmp_path, monkeypatch):
    import json
    import os
    import sys

    script = tmp_path / "yt-dlp"
    script.write_text(f"#!{sys.executable}\n" + TRACK_YTDLP)
    script.chmod(0o755)
    (tmp_path / "tracks.json").write_text(
        json.dumps({"manual": ["en"], "auto": ["en-orig"], "fail": "en", "error": error})
    )
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin")
    with pytest.raises(kind):
        real_captions("aaaaaaaaaaa")


@POSIX_STAND_IN
@pytest.mark.parametrize(
    ("tracks", "want"),
    [
        ({"auto": ["en"]}, None),
        ({"auto": ["en"], "fail": "en"}, None),  # YouTube refuses such a track for hours
        ({"auto": ["en-orig", "en"]}, "en-orig"),
        ({"auto": ["en-orig"], "fail": "en-orig"}, fetch.RateLimited),
        ({"manual": ["en"], "auto": []}, "en"),
    ],
)
def test_english_translated_from_a_dub_is_no_caption(tracks, want, tmp_path, monkeypatch):
    import json
    import os
    import sys

    script = tmp_path / "yt-dlp"
    script.write_text(f"#!{sys.executable}\n" + TRACK_YTDLP.replace("for 'en'", "for '{lang}'"))
    script.chmod(0o755)
    url = "https://x/?kind=asr&lang=ar&tlang=en"
    (tmp_path / "tracks.json").write_text(json.dumps({"manual": [], "en_url": url, **tracks}))
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin")
    if isinstance(want, str):
        assert want in real_captions("aaaaaaaaaaa")
    else:
        with pytest.raises(want or fetch.NoCaptions):
            real_captions("aaaaaaaaaaa")


def test_automatic_track_order_ignores_path_case_rules(tmp_path):
    # Windows paths sort without case ("en-gb" < "en-US"); the choice
    # follows the file names as strings on every platform.
    files = [PureWindowsPath(f"aaaaaaaaaaa.{x}.vtt") for x in ("en-gb", "en-US")]
    assert fetch.choose_track(files, "aaaaaaaaaaa", None).name == "aaaaaaaaaaa.en-US.vtt"


def test_choose_track_without_a_track_list(tmp_path):
    # When yt-dlp says nothing about who wrote the tracks, "en-orig" wins,
    # then "en", then the first file by name.
    files = [tmp_path / f"aaaaaaaaaaa.{x}.vtt" for x in ("en-US", "en-orig", "en")]
    for f in files:
        f.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nso it begins\n")
    assert fetch.choose_track(files, "aaaaaaaaaaa", None).name == "aaaaaaaaaaa.en-orig.vtt"
    assert fetch.choose_track(files[::2], "aaaaaaaaaaa", None).name == "aaaaaaaaaaa.en.vtt"
    assert fetch.choose_track(files[:1], "aaaaaaaaaaa", None).name == "aaaaaaaaaaa.en-US.vtt"
    assert fetch.choose_track(files, "aaaaaaaaaaa", {"en-US"}).name == "aaaaaaaaaaa.en-US.vtt"


def test_track_list_that_is_not_a_dict(tmp_path):
    (tmp_path / fetch.TRACKS_FILE).write_text("NA\n")
    assert fetch._human_langs(tmp_path) == set()
    (tmp_path / fetch.TRACKS_FILE).write_text("[]\n")
    assert fetch._human_langs(tmp_path) == set()
    assert fetch._human_langs(tmp_path / "missing") is None


def _decoding_run(raw: bytes):
    """A subprocess.run stand-in that decodes stdout as Python would.

    Without an explicit encoding, text mode uses the locale's code page,
    which on Windows is cp1252 rather than UTF-8.
    """

    def run(cmd, **kwargs):
        encoding = kwargs.get("encoding") or "cp1252"
        stdout = raw.decode(encoding, kwargs.get("errors", "strict"))
        return NS(stdout=stdout, returncode=0, stderr="", cmd=cmd)

    return run


def test_titles_are_read_as_utf8_whatever_the_locale():
    title = "日本語のタイトル – Café"
    raw = f"{A}\t{title}\n".encode()
    with patch.object(fetch.subprocess, "run", side_effect=_decoding_run(raw)) as call:
        videos = real_playlist("https://www.youtube.com/playlist?list=PLx")
    assert videos == [fetch.Video(A, title)]
    cmd = call.call_args[0][0]
    # yt-dlp is told to print UTF-8, not the locale's code page.
    assert cmd[cmd.index("--encoding") + 1] == "utf-8"


def test_undecodable_output_does_not_crash():
    raw = f"{A}\tBroken \x81 title\n".encode("latin-1")
    with patch.object(fetch.subprocess, "run", side_effect=_decoding_run(raw)):
        videos = real_playlist("https://www.youtube.com/playlist?list=PLx")
    assert videos == [fetch.Video(A, "Broken � title")]


def test_caption_requests_ask_for_utf8():
    proc = NS(stdout="", returncode=0, stderr="")
    with patch.object(fetch.subprocess, "run", return_value=proc) as call:
        with pytest.raises(fetch.NoCaptions):
            real_captions(A)
    cmd, kwargs = call.call_args[0][0], call.call_args[1]
    assert cmd[cmd.index("--encoding") + 1] == "utf-8"
    assert kwargs["encoding"] == "utf-8" and kwargs["errors"] == "replace"


def _track(*minutes: int, end: str = "\n\n") -> str:
    """A VTT with one ten-second cue at the start of each of the minutes."""
    cues = [f"00:{m:02d}:00.000 --> 00:{m:02d}:10.000\nsaid in minute {m}" for m in minutes]
    return "WEBVTT\n\n" + "\n\n".join(cues) + end


WHOLE = _track(*range(10))
FIRST_PART = _track(*range(6))
NO_BLANK_LINE = _track(*range(10), end="\n")
MID_WORD = FIRST_PART[:-7]  # "... said in min"
CUE = "00:05:00.000 --> 00:05:10.000\n"


@pytest.mark.parametrize(
    ("vtt", "duration", "cut", "certain"),
    [
        (WHOLE, 600, False, False),
        (WHOLE.replace("\n", "\r\n"), 600, False, False),
        (WHOLE, 611, False, False),  # the last word at 550 s: 90%
        (_track(*range(9), 2), 540, False, False),  # cues out of order: the latest end counts
        (FIRST_PART, 0, False, False),  # a live stream: the length is not known
        # One sign alone is a doubt.
        (WHOLE, 612, True, False),
        (FIRST_PART, 600, True, False),
        (NO_BLANK_LINE, 600, True, False),
        (WHOLE.rstrip("\n"), 600, True, False),
        (MID_WORD, 0, True, False),
        ("WEBVTT\n\n", 600, True, False),  # no captions at all: nothing to save
        ("WEBVTT", 600, True, False),
        ("", 600, True, False),
        # Both together are not, and no whole file stops inside a cue.
        (MID_WORD, 600, True, True),
        (_track(*range(6), end="\n"), 600, True, True),
        (WHOLE + "00:09:30.000 --> 00:0", 600, True, True),
        (WHOLE + "00:09:30.000 --> 00:10:00.000", 600, True, True),
        (WHOLE + "00:09:30.000 --> 00:10:00.000 align:st", 600, True, True),
        (WHOLE + CUE + "so<00:05:0", 0, True, True),
        (WHOLE + CUE + "so<00:05:01.000><c> we", 0, True, True),
        (WHOLE + CUE + "so<00:05:01.000><c> we</", 0, True, True),
        (WHOLE + CUE + "so<00:05:01.000><c> we</c>\n\n", 0, False, False),
        (WHOLE + CUE + "we love you <3", 0, True, False),  # words, not a tag
    ],
)
def test_a_cut_track_is_recognised(vtt, duration, cut, certain):
    why, sure = fetch._cut_short(vtt, duration)
    assert (bool(why), sure) == (cut, certain)


def test_every_place_a_rolling_track_can_be_cut_is_recognised():
    """Half a track never passes as whole, wherever the download stopped."""
    vtt = (Path(__file__).parent / "data" / "rolling_auto.vtt").read_text(encoding="utf-8")
    whole = max(c.end for c in clean.parse_cues(vtt))
    assert fetch._cut_short(vtt, whole) == ("", False)
    doubtful = []
    for n in range(len("WEBVTT\n\n"), len(vtt) // 2):
        why, certain = fetch._cut_short(vtt[:n], whole)
        assert why, vtt[:n][-40:]
        if not certain:
            doubtful.append(vtt[:n])
    # Only a cut exactly between two cues can be taken for captions that stop early.
    assert all(v.endswith("\n\n") or not clean.parse_cues(v) for v in doubtful)


def _downloads(monkeypatch, sent, duration=600):
    """Make YouTube send these tracks, one per download; returns what is left and the waits."""
    left, waits = list(sent), []

    def download(video_id, cookies_browser):
        vtt = left.pop(0)
        return vtt, *fetch._cut_short(vtt, duration)

    monkeypatch.setattr(fetch, "_download", download)
    monkeypatch.setattr(fetch.time, "sleep", waits.append)
    return left, waits


@pytest.mark.parametrize(
    ("sent", "want", "downloads"),
    [
        ([WHOLE], WHOLE, 1),
        ([FIRST_PART, WHOLE], WHOLE, 2),
        ([MID_WORD, WHOLE], WHOLE, 2),
        ([FIRST_PART, FIRST_PART], FIRST_PART, 2),  # music to the end: nothing is missing
        ([NO_BLANK_LINE, NO_BLANK_LINE], NO_BLANK_LINE, 2),  # only written differently
        ([MID_WORD, FIRST_PART, WHOLE], WHOLE, 3),
        ([MID_WORD, FIRST_PART, FIRST_PART], FIRST_PART, 3),
        ([MID_WORD, MID_WORD, WHOLE], WHOLE, 3),
        ([MID_WORD, FIRST_PART, _track(0, 1)], None, 3),
        ([MID_WORD, MID_WORD, MID_WORD], None, 3),  # certainly cut: the same each time is no proof
    ],
)
def test_a_cut_track_is_downloaded_again(sent, want, downloads, monkeypatch):
    left, waits = _downloads(monkeypatch, sent)
    if want is None:
        with pytest.raises(fetch.FetchFailed, match="incomplete"):
            real_captions("aaaaaaaaaaa")
    else:
        assert real_captions("aaaaaaaaaaa") == want
    assert len(sent) - len(left) == downloads
    assert waits == [fetch.AGAIN_AFTER] * (downloads - 1)


def test_a_track_cut_the_same_way_each_time_is_never_recorded_as_done(monkeypatch):
    monkeypatch.setattr(fetch, "captions", real_captions)
    cfg = config.Config("p", "", "F", "md", "home", False, True, 60)
    video = fetch.Video(A, "Talk")
    _downloads(monkeypatch, [MID_WORD] * 3)
    entry, _ = sync.process_one(video, cfg, None, None, dry_run=True)
    assert entry.status == "failed" and "incomplete 3 times" in entry.note
    _downloads(monkeypatch, [WHOLE])
    entry, _ = sync.process_one(video, cfg, None, None, dry_run=True)
    assert (entry.status, entry.word_count) == ("completed", 40)


def test_browser_cookies_go_to_every_request_and_only_when_set(monkeypatch):
    # A private playlist needs them for the listing and for each video.
    asked = []

    def run(cmd, **kwargs):
        asked.append(cmd)
        return NS(stdout=f"WARNING: not an entry\n{A}\tOne\n", returncode=0, stderr="")

    monkeypatch.setattr(fetch.subprocess, "run", run)
    for browser in ("firefox", ""):
        asked.clear()
        assert real_playlist("PL", browser) == [fetch.Video(A, "One")]
        with pytest.raises(fetch.NoCaptions):
            real_captions(A, browser)
        assert len(asked) == 2
        for cmd in asked:
            options = cmd[: cmd.index("--")]
            assert ("--cookies-from-browser" in options) == bool(browser)
            if browser:
                assert options[options.index("--cookies-from-browser") + 1] == browser


def test_the_playlist_asks_for_a_placeholder_title(monkeypatch):
    asked = []

    def run(cmd, **kwargs):
        asked.append(cmd)
        return NS(stdout=f"{A}\t[Unavailable video]\n", returncode=0, stderr="")

    monkeypatch.setattr(fetch.subprocess, "run", run)
    assert (
        real_playlist("https://www.youtube.com/playlist?list=PLx")[0].title == "[Unavailable video]"
    )
    assert "%(id)s\t%(title|[Unavailable video])s" in asked[0]
    # The rename guard has to know the placeholder, or files would be renamed to it.
    assert sync.PLACEHOLDER_TITLE.match(fetch.TITLE_FIELD.split("|")[1])


def test_the_lengths_of_a_playlists_videos(monkeypatch):
    asked = []

    def run(cmd, **kwargs):
        asked.append(cmd)
        return NS(stdout=f"{A}\t61.0\nb1234567890\tNA\nbad\t5\n", returncode=0, stderr="")

    monkeypatch.setattr(fetch.subprocess, "run", run)
    assert fetch.durations("https://www.youtube.com/playlist?list=PLx") == {A: 61.0}
    assert "%(id)s\t%(duration)s" in asked[0]


@POSIX_STAND_IN
def test_the_videos_length_comes_from_ytdlp(tmp_path, monkeypatch):
    import json
    import os
    import sys

    script = tmp_path / "yt-dlp"
    script.write_text(f"#!{sys.executable}\n" + TRACK_YTDLP)
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin")
    for duration, why in [("1", ""), ("60", "end at 1s of a video of 60s"), ("NA", "")]:
        video = {"manual": [], "auto": AUTO, "duration": duration}
        (tmp_path / "tracks.json").write_text(json.dumps(video))
        assert fetch._download("aaaaaaaaaaa", "")[1:] == (why, False)


@POSIX_STAND_IN
@pytest.mark.parametrize(
    ("video", "lang", "kind"),
    [
        ({"manual": ["en-GB"], "auto": AUTO}, "en-GB", "human"),
        ({"manual": [], "auto": AUTO}, "en-orig", "automatic"),
        ({"manual": ["es"], "auto": AUTO}, "en-orig", "automatic"),
    ],
)
def test_the_captions_say_which_track_they_are(video, lang, kind, tmp_path, monkeypatch):
    import json
    import stat
    import sys

    script = tmp_path / "yt-dlp"
    script.write_text(f"#!{sys.executable}\n" + TRACK_YTDLP)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "tracks.json").write_text(json.dumps(video))
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin")
    got = real_captions("aaaaaaaaaaa")
    assert isinstance(got, str) and (got.lang, got.kind) == (lang, kind)
    assert got.fetched_at.endswith("+00:00")


def test_a_transcript_records_the_captions_it_was_made_from(monkeypatch):
    from yt2drive.pipeline import format as fmt

    monkeypatch.setattr(fetch, "captions", real_captions)
    cfg = config.Config("p", "", "F", "md", "home", False, True, 60)
    monkeypatch.setattr(fetch.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        fetch, "_download", lambda v, c: (fetch.Captions(WHOLE, "en-orig", "automatic"), "", False)
    )
    entry, _ = sync.process_one(fetch.Video(A, "Talk"), cfg, None, None, dry_run=True)
    assert (entry.caption_lang, entry.caption_kind) == ("en-orig", "automatic")
    assert entry.captions_fetched_at and entry.captions_sha256 == fmt.raw_checksum(WHOLE)
    body = clean.vtt_to_text(WHOLE)[0]
    assert entry.text_sha256 == fmt.body_checksum(body)
    doc = fmt.build_markdown("Talk", A, body, fmt.SOURCE_CAPTIONS)
    assert fmt.body_checksum(fmt.split_document(doc)[1]) == entry.text_sha256
