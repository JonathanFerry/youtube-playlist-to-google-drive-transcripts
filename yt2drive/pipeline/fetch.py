"""
fetch.py - YouTube access via yt-dlp.

Captions are written to a temporary directory and read back, then the
directory is removed. yt-dlp has no stdout mode for subtitles, so this is
the closest available to "nothing persists locally".
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from yt2drive.pipeline import log as plog
from yt2drive.pipeline.clean import CUE_TIMING, in_capitals, parse_cues, vtt_to_text
from yt2drive.pipeline.format import VIDEO_ID

log = plog.get("fetch")

TIMEOUT = 300
YTDLP = "yt-dlp"
YTDLP_MISSING = (
    "yt-dlp was not found on PATH. Install it with `brew install yt-dlp` (macOS) "
    "or `pipx install yt-dlp`, then re-run."
)
# yt-dlp prints with the locale's encoding unless told otherwise, and on
# Windows that is a legacy code page that cannot hold most titles. Ask for
# UTF-8 and read it back as UTF-8, whatever the locale.
# The user's own yt-dlp configuration is left out: an option there, such as
# --download-archive or --convert-subs, could hide videos or captions.
COMMON_ARGS = ["--ignore-config", "--encoding", "utf-8"]


@dataclass
class Video:
    video_id: str
    title: str


class Unavailable(Exception):
    """Video is private, deleted, or otherwise not retrievable."""


class NoCaptions(Exception):
    """Video exists but has no usable caption track."""


class RateLimited(Exception):
    """YouTube is throttling. Says nothing about the video itself.

    Kept apart from Unavailable because it is transient: it counts as a
    failure for the circuit breaker, while 'unavailable' does not.
    """


class FetchFailed(RuntimeError):
    """yt-dlp failed without saying the video is gone: a network error, a
    timeout, a premiere not yet out, an unrecognised message. Retryable,
    and a failure for the circuit breaker, unlike Unavailable (see
    sync.failure_category for which repeats it does not count)."""


class PlaylistIncomplete(RuntimeError):
    """The playlist listing did not finish. A partial list must never be
    treated as the playlist: everything missing from it would look
    removed."""


RATE_LIMIT_MARKERS = (
    "http error 429",
    "too many requests",
    "not a bot",  # "Sign in to confirm you're not a bot", either apostrophe
    "rate-limited",
    "rate limited",
    # A throttled session can be told "Video unavailable. This content
    # isn't available, try again later." That is not about the video.
    "try again later",
)

# A server fault at YouTube: temporary, and says nothing about the
# playlist or video, although its text ("Service Unavailable") can look
# as if it does.
SERVER_ERROR = re.compile(r"http error 5\d\d\b|\b5\d\d service unavailable", re.IGNORECASE)
# A network failure on this computer, as Python words it inside yt-dlp's
# message: "<urlopen error [Errno 35] Resource temporarily unavailable>".
# Also temporary, and also easy to misread as "this playlist is unavailable".
NETWORK_ERROR = re.compile(
    r"urlopen error|\[errno -?\d+\]|temporarily unavailable|timed out|"
    r"connection (?:reset|refused|aborted)|network is unreachable|no route to host",
    re.IGNORECASE,
)


def _is_rate_limited(stderr: str) -> bool:
    low = stderr.lower()
    return any(marker in low for marker in RATE_LIMIT_MARKERS)


def _is_temporary(stderr: str) -> bool:
    """A YouTube server fault or a local network failure: retry later."""
    return bool(SERVER_ERROR.search(stderr) or NETWORK_ERROR.search(stderr))


def ytdlp_path() -> str | None:
    """Where yt-dlp is installed, or None."""
    return shutil.which(YTDLP)


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run yt-dlp; a missing program stops the run with install instructions."""
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )
    except FileNotFoundError:
        raise SystemExit(YTDLP_MISSING) from None


def _base_cmd(cookies_browser: str) -> list[str]:
    cmd = [YTDLP, *COMMON_ARGS]
    if cookies_browser:
        cmd += ["--cookies-from-browser", cookies_browser]
    return cmd


# The title of a playlist entry. YouTube may list a private or deleted video
# with no title at all, which yt-dlp prints as "NA". Asking yt-dlp for this
# default instead gives such an entry a placeholder title, like the ones
# YouTube uses, and leaves a video really called "NA" alone.
TITLE_FIELD = "title|[Unavailable video]"


def playlist(url: str, cookies_browser: str = "") -> list[Video]:
    """Enumerate the playlist. Raises if it cannot be read at all."""
    return [Video(vid, title) for vid, title in _listing(url, cookies_browser, TITLE_FIELD)]


def durations(url: str, cookies_browser: str = "") -> dict[str, float]:
    """The length in seconds of each video of a playlist. One whose length
    YouTube does not give (private, deleted, not out yet) is left out."""
    out = {}
    for vid, length in _listing(url, cookies_browser, "duration"):
        try:
            out[vid] = float(length)
        except ValueError:  # "NA"
            pass
    return out


def _listing(url: str, cookies_browser: str, field: str) -> list[tuple[str, str]]:
    """(video ID, field) of each playlist entry, in order.

    An empty result is treated as an error rather than an empty playlist,
    because a failed fetch and a genuinely empty playlist look identical
    and the difference matters.
    """
    cmd = _base_cmd(cookies_browser) + [
        "--flat-playlist",
        "--print",
        f"%(id)s\t%({field})s",
        "--",
        url,
    ]
    try:
        proc = _run(cmd)
    except subprocess.TimeoutExpired:
        raise PlaylistIncomplete(f"playlist listing timed out after {TIMEOUT}s") from None

    videos, bad_ids = [], 0
    for line in proc.stdout.splitlines():
        if "\t" in line:
            vid, value = line.split("\t", 1)
            if not VIDEO_ID.fullmatch(vid.strip()):
                bad_ids += 1
                continue
            videos.append((vid.strip(), value.strip()))
    if bad_ids:
        log.warning(f"  skipped {bad_ids} playlist entries without a valid video ID")

    if proc.returncode != 0 and videos:
        raise PlaylistIncomplete(
            f"yt-dlp exited {proc.returncode} after listing {len(videos)} videos; "
            "the list may be incomplete, so nothing was changed.\n" + proc.stderr.strip()[-400:]
        )
    if not videos:
        if _is_rate_limited(proc.stderr):
            raise RateLimited("YouTube is throttling the playlist listing; try again later")
        # Checked before the playlist's own messages: "HTTP Error 503:
        # Service Unavailable" is YouTube's fault, and "Resource temporarily
        # unavailable" the network's, not the playlist's.
        if proc.returncode != 0 and (
            _is_temporary(proc.stderr) or not _is_about_the_playlist(proc.stderr)
        ):
            last = proc.stderr.strip().splitlines()
            raise FetchFailed(
                "could not list the playlist: "
                + (last[-1][:200] if last else f"yt-dlp exited {proc.returncode}")
            )
        raise Unavailable(
            "Playlist returned no videos. Check the URL is correct and the "
            "playlist is public or unlisted.\n" + proc.stderr.strip()[:400]
        )
    return videos


# yt-dlp messages that mean the playlist itself cannot be read: a wrong
# URL, or a private or deleted playlist.
PLAYLIST_MARKERS = ("does not exist", "private", "unavailable", "not available", "unsupported url")


def _is_about_the_playlist(stderr: str) -> bool:
    low = stderr.lower()
    return any(marker in low for marker in PLAYLIST_MARKERS)


def unique(videos: list[Video]) -> tuple[list[Video], int]:
    """Drop repeat entries of the same video, keeping the first.

    A playlist can list one video more than once. Each entry would
    otherwise be processed and uploaded, leaving two copies in Drive with
    the manifest pointing at only the second. Returns the unique videos and
    how many repeats were dropped.
    """
    seen, out = set(), []
    for v in videos:
        if v.video_id not in seen:
            seen.add(v.video_id)
            out.append(v)
    return out, len(videos) - len(out)


# Messages that are about the video itself. Anything else is treated as a
# failure of the fetch, not a fact about the video.
PERMANENT_MARKERS = (
    ("private video", "private video"),
    ("video is private", "private video"),
    ("video unavailable", "deleted or removed"),
    ("has been removed", "deleted or removed"),
    ("account associated with this video has been terminated", "deleted or removed"),
    ("this video is no longer available", "deleted or removed"),
    ("confirm your age", "age-restricted"),
    ("not available in your country", "region-blocked"),
    ("members-only", "members only"),
    ("join this channel", "members only"),
)


def _why(stderr: str) -> str:
    """The permanent reason in a yt-dlp error, or '' if there is none."""
    low = stderr.lower()
    for marker, reason in PERMANENT_MARKERS:
        if marker in low:
            return reason
    return ""


# Caption languages requested from yt-dlp, in download order. en-orig is
# the untranslated speech-recognition track. The plain "en" auto track is
# often refused with 429 while the others download fine, and a failed
# track aborts the rest, so "en" goes last and everything else is already
# on disk when it fails. "en-.*" (a regex) asks for any other regional
# English track a person wrote, such as en-CA or en-AU.
#
# When a person wrote captions in other languages, yt-dlp also offers each
# of them machine-translated into English, named en-ar, en-de and so on,
# which "en-.*" would match too. NO_TRANSLATIONS leaves them out: they are
# not what was said, and dozens of them in a row end in a 429 before the
# real English track is reached.
NO_TRANSLATIONS = ["--extractor-args", "youtube:skip=translated_subs"]
SUB_LANGS = "en-orig,en-US,en-GB,en-.*,en"
# Human-written tracks in order of preference; other en-* follow, A to Z.
HUMAN_ORDER = ("en", "en-US", "en-GB")
# A person's track with fewer words than this share of the automatic one
# leaves out too much of what was said.
COMPLETE = 0.8
TRACKS_FILE = "tracks.json"
AUTO_EN_FILE = "auto-en.txt"  # the address of the automatic "en" track
DURATION_FILE = "duration.txt"  # the video's length in seconds
# YouTube now and then sends only the first part of a track, and yt-dlp reports
# success. Whole tracks end with a blank line, at 95% of the video or later in
# nearly every case; one that does not is downloaded again before it is used.
REACHES = 0.9
# A tag that stops before its ">": "<00:01:0", "<c", "</". Not "I <3".
OPEN_TAG = re.compile(r"<(?:/?(?:c[\w.]*)?|\d\d[\d:.]*)$")
DOWNLOADS = 3
AGAIN_AFTER = 5  # seconds


def _lang(path: Path, video_id: str) -> str:
    """The language code in a caption file name: <id>.<lang>.vtt."""
    return path.name[len(video_id) + 1 : -len(".vtt")]


def _human_langs(tmpdir: Path) -> set[str] | None:
    """Languages of the human-written tracks, or None when yt-dlp did not say.

    yt-dlp writes the video's "subtitles" field (tracks written by a
    person; automatic captions are a separate field) before it downloads
    any track.
    """
    try:
        text = (tmpdir / TRACKS_FILE).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        tracks = json.loads(text)
    except ValueError:
        return set()  # "NA": the video has no human-written tracks
    return set(tracks) if isinstance(tracks, dict) else set()


def _en_is_translated(tmpdir: Path) -> bool:
    """Whether the automatic "en" track is another language's captions
    (those of a dub, say) translated into English by YouTube."""
    try:
        address = (tmpdir / AUTO_EN_FILE).read_text(encoding="utf-8")
    except OSError:
        return False
    return "tlang=" in address


def _duration(tmpdir: Path) -> float:
    """The video's length in seconds, or 0 when yt-dlp did not say."""
    try:
        return float((tmpdir / DURATION_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):  # ValueError: "NA", a live stream
        return 0.0


def choose_track(files: list[Path], video_id: str, human: set[str] | None) -> Path:
    """The caption file to use, by a fixed order.

    1. A human-written English track: en, en-US, en-GB, then any other
       en-* from A to Z. Not when it is a broadcaster's live captions
       or incomplete, and there is an automatic track (see _falls_short).
    2. Otherwise an automatic one: en-orig, then en, then the rest by
       file name. en-orig is the speech as recognised. On a video with
       dubbed audio, en can be another language's captions translated
       back into English.

    When yt-dlp did not say which tracks are human-written (`human` is
    None), every file is ranked as in step 2.
    """
    by_lang = {_lang(f, video_id): f for f in files}
    written = [x for x in by_lang if x in (human or ()) and (x == "en" or x.startswith("en-"))]
    automatic = [f for f in files if _lang(f, video_id) not in (human or ())]
    if written:
        chosen = by_lang[min(written, key=_human_rank)]
        if not automatic or not _falls_short(chosen, _best_automatic(automatic, video_id)):
            return chosen
    return _best_automatic(automatic or files, video_id)


def _best_automatic(files: list[Path], video_id: str) -> Path:
    by_lang = {_lang(f, video_id): f for f in files}
    # By name as a plain string: Windows paths compare without case.
    return by_lang.get("en-orig") or by_lang.get("en") or min(files, key=lambda f: f.name)


def _falls_short(written: Path, automatic: Path) -> bool:
    """Whether a track listed as a person's is worse than the automatic one.

    Television channels upload the closed captions of the broadcast, typed
    live: in capitals, and often with many words left out. A person's
    track can also cover the start of a video only, or sum up what is said.
    """
    person, speech = (
        vtt_to_text(f.read_text(encoding="utf-8", errors="replace"))[0]
        for f in (written, automatic)
    )
    if in_capitals(person) and not in_capitals(speech):
        return True
    return len(person.split()) < COMPLETE * len(speech.split())


def _human_rank(lang: str) -> tuple[int, str]:
    if lang in HUMAN_ORDER:
        return HUMAN_ORDER.index(lang), ""
    return len(HUMAN_ORDER), lang


def _stops_inside_a_cue(text: str) -> bool:
    """Whether a track stops where no whole file does: in or right after a
    timing line, or inside a tag. A line of words that stops proves nothing."""
    block = text.rsplit("\n\n", 1)[-1].strip("\n").split("\n")
    if not block[0] or block[0].startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
        return False
    if not any(CUE_TIMING.search(line) for line in block[:-1]):
        return True
    last = text[text.rfind("\n") + 1 :]
    return bool(OPEN_TAG.search(last)) or len(re.findall(r"<c[.>]", last)) > last.count("</c>")


def _cut_short(vtt: str, duration: float) -> tuple[str, bool]:
    """Why a track may be only the first part of itself ("" if it looks
    whole), and whether that is certain.

    It is certain when the track stops inside a cue, or when it both lacks
    the blank line at the end and stops well before the video does. Either
    of those two alone is only a doubt: a file may be written without the
    blank line, and captions may stop early (music at the end, say).
    """
    text = vtt.replace("\r\n", "\n").replace("\r", "\n")
    if _stops_inside_a_cue(text):
        return "stop in the middle of a caption", True
    ended = text.endswith("\n\n")
    end = max((c.end for c in parse_cues(text)), default=0.0)
    if end < REACHES * duration:
        # A track with no cues at all has no text to save as if it were whole.
        return f"end at {end:.0f}s of a video of {duration:.0f}s", not ended and end > 0
    return ("" if ended else "have no blank line at the end"), False


class Captions(str):
    """A caption track's WebVTT text, and where it came from.

    A str, so every caller that wants the text has it. lang is the track's
    language code ("en", "en-orig", "en-GB"); kind is "human" for a track a
    person wrote, "automatic" for YouTube's speech recognition, "" when
    yt-dlp did not list which tracks a person wrote; fetched_at is when it
    was downloaded (UTC, ISO 8601). Recorded in the manifest, not the file.
    """

    lang = kind = fetched_at = ""

    def __new__(cls, text: str, lang: str = "", kind: str = "", fetched_at: str = ""):
        track = super().__new__(cls, text)
        track.lang, track.kind, track.fetched_at = lang, kind, fetched_at
        return track


def _received(vtt: str) -> str:
    if isinstance(vtt, Captions):
        vtt.fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return vtt


def captions(video_id: str, cookies_browser: str = "") -> str:
    """Return the raw English VTT for a video, whole, as a Captions.

    A track that looks cut short is downloaded again. If that is only a
    doubt (see _cut_short), it is used when a second download is the same,
    since some captions do stop early. One that is certainly cut is never
    used, however often it comes back the same. Raises FetchFailed when no
    download can be used, so the video is tried again on the next run, and
    whatever _download raises.
    """
    vtt, why, certain = _download(video_id, cookies_browser)
    for _ in range(DOWNLOADS - 1):
        if not why:
            return _received(vtt)
        log.debug(f"{video_id}: the captions {why}; downloading them again")
        time.sleep(AGAIN_AFTER)
        before = vtt
        vtt, why, certain = _download(video_id, cookies_browser)
        if why and not certain and vtt == before:
            log.info(f"        the captions {why}; a second download is the same, so they are used")
            return _received(vtt)
    if why:
        raise FetchFailed(f"captions came back incomplete {DOWNLOADS} times")
    return _received(vtt)


def _download(video_id: str, cookies_browser: str) -> tuple[str, str, bool]:
    """One download of a video's English VTT, and what _cut_short says of it.

    Requests the English tracks in SUB_LANGS and returns the one
    choose_track picks: a track written by a person when there is a good
    one, else the automatic captions. Raises NoCaptions when
    yt-dlp succeeds but no English track exists, Unavailable when YouTube
    says the video itself is gone or restricted, RateLimited when it is
    throttling, and FetchFailed for anything else.
    """
    url = f"https://www.youtube.com/watch?v={video_id}"

    with tempfile.TemporaryDirectory(prefix="tp-") as tmp:
        tmpdir = Path(tmp)
        cmd = _base_cmd(cookies_browser) + [
            *NO_TRANSLATIONS,
            "--skip-download",
            "--write-sub",
            "--write-auto-sub",
            "--sub-lang",
            SUB_LANGS,
            "--sub-format",
            "vtt",
            "--print-to-file",
            "%(subtitles)j",
            str(tmpdir / TRACKS_FILE),
            "--print-to-file",
            "%(automatic_captions.en.0.url)s",
            str(tmpdir / AUTO_EN_FILE),
            "--print-to-file",
            "%(duration)s",
            str(tmpdir / DURATION_FILE),
            "-o",
            str(tmpdir / "%(id)s"),
            "--",
            url,
        ]
        try:
            proc = _run(cmd)
        except subprocess.TimeoutExpired:
            raise FetchFailed(f"yt-dlp timed out after {TIMEOUT}s") from None

        files = sorted(tmpdir.glob("*.vtt"), key=lambda f: f.name)
        human = _human_langs(tmpdir)
        if "en" not in (human or ()) and _en_is_translated(tmpdir):
            # Not what was said. YouTube often refuses it with a 429 too,
            # which then says nothing about the next video.
            files = [f for f in files if _lang(f, video_id) != "en"]
            if not files and (proc.returncode == 0 or "for 'en':" in proc.stderr):
                raise NoCaptions("only English captions translated from another language")
        if not files:
            if _is_rate_limited(proc.stderr):
                raise RateLimited("YouTube is throttling caption requests")
            if proc.returncode != 0:
                reason = _why(proc.stderr)
                if reason:
                    raise Unavailable(reason)
                last = proc.stderr.strip().splitlines()
                raise FetchFailed(last[-1][:160] if last else f"yt-dlp exited {proc.returncode}")
            raise NoCaptions("no English caption track")

        wanted = {x for x in human or () if x == "en" or x.startswith("en-")}
        got = {_lang(f, video_id) for f in files}
        if wanted and not wanted & got and proc.returncode != 0:
            # A person's English track exists but did not arrive. Try again
            # later rather than settle for the automatic captions.
            if _is_rate_limited(proc.stderr):
                raise RateLimited("YouTube is throttling caption requests")
            last = proc.stderr.strip().splitlines() or ["no reason given"]
            raise FetchFailed(f"human captions not downloaded: {last[-1][:160]}")
        chosen = choose_track(files, video_id, human)
        lang = _lang(chosen, video_id)
        kind = "" if human is None else ("human" if lang in human else "automatic")
        vtt = Captions(chosen.read_text(encoding="utf-8", errors="replace"), lang, kind)
        return vtt, *_cut_short(vtt, _duration(tmpdir))
