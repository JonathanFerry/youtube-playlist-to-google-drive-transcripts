"""
clean.py - WebVTT to clean prose.

YouTube's automatic captions roll. Each cue shows two lines: the line
already shown, then the line being spoken, with a timing tag before each
word. Between cues a ~10 ms cue shows the finished line again, followed
by a blank line. Naive concatenation repeats most sentences two or three
times.

The cleaner reads that layout: the last line of a rolling cue is new,
whatever it says, so speech the speaker really repeats ("no no", "in
Paris, in Paris") is kept. The lines above it are dropped only when the
cue before did show them, and only while it was still on the screen: a
cue ends, and one that starts after a pause opens on an empty screen, so
a line said again after the pause is said again, not carried over.

Inline word timings (<00:00:01.234>) alone do not make a track rolling:
a person can time captions too, and then each cue's lines are all new. A
timed track rolls when most of its cues open with the line on the screen.
Any other track, such as captions written by a person, keeps every line
of every cue, in order, with two exceptions. A cue given again with the
same times and text is drawn twice on the screen, not said twice. And
live television captions grow: each cue shows the lines of the one
before, scrolled, with a word or a line added. In a track made that way,
only what each cue adds is kept.

Cue identifiers (the optional line before a timing line) are not text
and are dropped; a number inside a cue's text is speech and is kept.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

# Raise this when a change here, or to which captions are used (fetch.py),
# changes the text of a transcript: `yt2drive refresh` makes again those
# recorded with a lower number. 1: from 1.3.0's rolling-caption cleaner on
# (a transcript made before then has none recorded). 2: typed formatting
# tags and English translated from a dub are gone (1.4.1), and a word that
# starts with a dot keeps the space before it (1.4.2). 3: captions that grow
# word by word, and cues given more than once, no longer repeat (1.4.3).
# 4: a broadcaster's live captions give way to the automatic ones (1.4.4).
# Not raised for 1.4.6, which changes only tracks that are timed but do not
# roll: rare, and `yt2drive refresh --short` finds what they left out. Nor
# for the pause rule after it (SCREEN_GAP): on 40 real rolling tracks the
# text is the same, byte for byte, so no transcript needs making again.
TEXT_RULES = 4

GROWING_CUES = 8  # a track with fewer pairs of cues is too short to call growing
SNAPSHOT = 0.05  # seconds: a rolling cue this short only repeats a finished line
# seconds: a cue that starts this long after the last one ended opens on an
# empty screen. YouTube's rolling cues follow one another with no gap (in 40
# tracks checked: 65,714 of 66,117 changes, the rest within 0.05 s); after a
# real pause the next cue holds only the new line.
SCREEN_GAP = 1.0

TIMING_TAG = re.compile(r"<\d{2}:\d{2}:\d{2}\.\d{3}>|<\d{2}:\d{2}\.\d{3}>")
ANY_TAG = re.compile(r"<[^>]+>")
# Markup typed into the captions as text ("&lt;i&gt;"): seen once unescaped.
TYPED_TAG = re.compile(r"</?(?:i|b|u|font)(?:\s[^<>]*)?>", re.I)
TIMESTAMP = r"(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})"
CUE_TIMING = re.compile(TIMESTAMP + r"\s+-->\s+" + TIMESTAMP)
# A leading speaker label: "[JOHN]", "- [Man]:", "[Speaker 2]". Only a
# short capitalised name without digits counts, so spoken text that opens
# with brackets ("[2019] was...", "[sic]") is kept.
SPEAKER_MARK = re.compile(
    r"^\s*(-\s*)?\[(?:[A-ZÀ-ÖØ-Þ][^\W\d_]*(?:[ .'-]+[^\W\d_]+){0,3}\.?|[Ss]peaker \d+)\]\s*:?\s*"
)
NONSPEECH = re.compile(r"\[(music|applause|laughter|inaudible|clears throat)[^\]]*\]", re.I)
TURN_MARK = re.compile(r">>\s*")
WS = re.compile(r"\s+")
# Not before a word that starts with a dot: ".NET", ".env", ".22".
PUNCT_SPACE = re.compile(r"\s+([,!?;:]|\.(?!\w))")


@dataclass
class Cue:
    start: float
    end: float
    lines: list[str] = field(default_factory=list)
    timed: bool = False  # raw text carried inline word timings
    newest: str = ""  # the cue's last line, cleaned; "" when that line is blank


def _seconds(h, m, s, ms) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def _clean_line(raw: str) -> str:
    s = TIMING_TAG.sub("", raw)
    s = ANY_TAG.sub("", s)
    s = TYPED_TAG.sub("", html.unescape(s))
    s = NONSPEECH.sub("", s)
    s = SPEAKER_MARK.sub("", s)
    s = TURN_MARK.sub("", s)
    return WS.sub(" ", s).strip()


def parse_cues(vtt: str) -> list[Cue]:
    """Split a WebVTT file into timed cues of cleaned text lines.

    A block is a run of non-empty lines. Only a truly empty line ends a
    block: YouTube puts a line holding a single space inside its cues.
    Blocks without a timing line (the WEBVTT header, NOTE, STYLE, REGION)
    carry no speech and are skipped.
    """
    cues: list[Cue] = []
    lines = vtt.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    block: list[str] = []
    for raw in lines + [""]:
        if raw != "":
            block.append(raw)
            continue
        if block:
            cue = _cue_from_block(block)
            if cue is not None:
                cues.append(cue)
            block = []
    return cues


def _cue_from_block(block: list[str]) -> Cue | None:
    if block[0].startswith(("NOTE", "STYLE", "REGION")):
        return None
    for i, line in enumerate(block):
        m = CUE_TIMING.search(line)
        if m:
            start = _seconds(*m.groups()[:4])
            end = _seconds(*m.groups()[4:])
            raw = block[i + 1 :]
            text = [c for c in (_clean_line(t) for t in raw) if c]
            newest = _clean_line(raw[-1]) if raw else ""
            return Cue(start, end, text, any(TIMING_TAG.search(t) for t in raw), newest)
    return None


def _rolling(cues: list[Cue]) -> list[str] | None:
    """The lines of a rolling track, each once; None for any other track.

    A rolling cue is the line or lines already shown, then a new one. Its
    last line is new even when it repeats the one above. A snapshot cue
    (~10 ms, or ending in a blank line) has no new line. A line is dropped
    only when the cue before showed it and had not ended more than
    SCREEN_GAP before this one began, so nothing else can be lost.
    """
    shown: list[str] = []
    shown_until = 0.0  # when the cue that showed them ended
    out: list[str] = []
    carried = fresh = 0  # cues with lines above the new one: shown before, or not
    for c in cues:
        if c.start - shown_until > SCREEN_GAP:
            shown = []  # the screen emptied during the pause: nothing is carried over
        new = bool(c.newest) and c.end - c.start > SNAPSHOT
        could = len(c.lines) - new
        n = min(could, len(shown))
        while n and shown[-n:] != c.lines[:n]:
            n -= 1
        if could:
            carried, fresh = carried + (n > 0), fresh + (n == 0)
        out += c.lines[n:]
        if c.lines:
            shown, shown_until = c.lines, c.end
    return out if carried > fresh else None


def _distinct(cues: list[Cue]) -> list[Cue]:
    """The cues without those given again with the same times and text."""
    seen = set()
    out = []
    for c in cues:
        key = (c.start, c.end, tuple(c.lines))
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


def _carried(before: list[str], now: list[str]) -> int:
    """How many lines of the last cue this one still shows, its last line
    perhaps longer by now."""
    n = min(len(before), len(now))
    while n:
        old, new = before[-n:], now[:n]
        longer = new[-1] == old[-1] or new[-1].startswith(old[-1] + " ")
        if old[:-1] == new[:-1] and longer:
            break
        n -= 1
    return n


def _growing(cues: list[Cue]) -> list[str] | None:
    """The lines of a track whose cues grow, each once; None for any other track.

    One cue that opens with the line before it is speech ("No." - "No. Never.").
    Only a track where most cues carry on the last one is made this way.
    """
    shown = [c.lines for c in cues if c.lines]
    pairs = list(zip(shown, shown[1:], strict=False))
    if len(pairs) < GROWING_CUES:
        return None
    if sum(a != b and _carried(a, b) > 0 for a, b in pairs) <= len(pairs) / 2:
        return None
    out = list(shown[0])
    for before, now in pairs:
        n = _carried(before, now)
        out[len(out) - n :] = now
    return out


def in_capitals(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return sum(c.isupper() for c in letters) > len(letters) / 2


def vtt_to_text(vtt: str) -> tuple[str, dict]:
    """Return (prose, stats). Stats are for reporting, not control flow."""
    cues = parse_cues(vtt)
    raw = [t for c in cues for t in c.lines]
    kept = _rolling(cues) if any(c.timed for c in cues) else None
    if kept is None:
        cues = _distinct(cues)
        kept = _growing(cues) or [t for c in cues for t in c.lines]
    body = WS.sub(" ", " ".join(kept)).strip()
    body = PUNCT_SPACE.sub(r"\1", body)
    return body, {
        "raw_lines": len(raw),
        "kept_lines": len(kept),
        "words": len(body.split()),
    }
