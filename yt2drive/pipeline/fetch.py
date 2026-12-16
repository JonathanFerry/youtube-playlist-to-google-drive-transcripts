"""
fetch.py - YouTube access via yt-dlp.

Captions are written to a temporary directory and read back, then the
directory is removed. yt-dlp has no stdout mode for subtitles, so this is
the closest available to "nothing persists locally".
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from yt2drive.pipeline import log as plog

log = plog.get("fetch")

TIMEOUT = 300
YTDLP = "yt-dlp"
YTDLP_MISSING = (
    "yt-dlp was not found on PATH. Install it with `brew install yt-dlp` (macOS) "
    "or `pipx install yt-dlp`, then re-run."
)
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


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
    """yt-dlp failed for a reason that says nothing about the video:
    a network error, a timeout, an unrecognised message. Retryable, and
    counted by the circuit breaker, unlike Unavailable."""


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
)


def _is_rate_limited(stderr: str) -> bool:
    low = stderr.lower()
    return any(marker in low for marker in RATE_LIMIT_MARKERS)


def ytdlp_path() -> str | None:
    """Where yt-dlp is installed, or None."""
    return shutil.which(YTDLP)


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run yt-dlp; a missing program stops the run with install instructions."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
    except FileNotFoundError:
        raise SystemExit(YTDLP_MISSING) from None


def _base_cmd(cookies_browser: str) -> list[str]:
    cmd = [YTDLP]
    if cookies_browser:
        cmd += ["--cookies-from-browser", cookies_browser]
    return cmd


def playlist(url: str, cookies_browser: str = "") -> list[Video]:
    """Enumerate the playlist. Raises if it cannot be read at all.

    An empty result is treated as an error rather than an empty playlist,
    because a failed fetch and a genuinely empty playlist look identical
    and the difference matters.
    """
    cmd = _base_cmd(cookies_browser) + [
        "--flat-playlist",
        "--print",
        "%(id)s\t%(title)s",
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
            vid, title = line.split("\t", 1)
            if not VIDEO_ID.fullmatch(vid.strip()):
                bad_ids += 1
                continue
            videos.append(Video(vid.strip(), title.strip()))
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
        if proc.returncode != 0 and not _is_about_the_playlist(proc.stderr):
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


def captions(video_id: str, cookies_browser: str = "") -> str:
    """Return the raw English VTT for a video.

    Requests the en-orig, en-US and en tracks (see below) and returns the
    "en" track when it arrived, else the first that did. The suffix alone
    does not prove a track was written by a person. Raises NoCaptions when
    yt-dlp succeeds but no English track exists, Unavailable when YouTube
    says the video itself is gone or restricted, RateLimited when it is
    throttling, and FetchFailed for anything else.
    """
    url = f"https://www.youtube.com/watch?v={video_id}"

    with tempfile.TemporaryDirectory(prefix="tp-") as tmp:
        tmpdir = Path(tmp)
        # en-orig is the untranslated speech-recognition track. The plain
        # "en" auto track is often refused with 429 while en-orig downloads
        # fine, and a failed track aborts the rest - so en-orig goes first
        # and is already on disk when "en" fails. Some videos have no
        # en-orig but list their original track as en-US, which also
        # downloads fine, so it goes before "en" too.
        cmd = _base_cmd(cookies_browser) + [
            "--skip-download",
            "--write-sub",
            "--write-auto-sub",
            "--sub-lang",
            "en-orig,en-US,en",
            "--sub-format",
            "vtt",
            "-o",
            str(tmpdir / "%(id)s"),
            "--",
            url,
        ]
        try:
            proc = _run(cmd)
        except subprocess.TimeoutExpired:
            raise FetchFailed(f"yt-dlp timed out after {TIMEOUT}s") from None

        files = sorted(tmpdir.glob("*.vtt"))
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

        # "en" is the manual track when one exists, so it wins when it
        # arrived. Filenames carry no manual/auto marker to go on.
        chosen = next((f for f in files if f.name.endswith(".en.vtt")), files[0])
        return chosen.read_text(encoding="utf-8", errors="replace")
