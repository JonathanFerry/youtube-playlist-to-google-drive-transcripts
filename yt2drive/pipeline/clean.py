"""
clean.py - WebVTT to clean prose.

YouTube's automatic captions roll. Each cue shows two lines: the line
already shown, then the line being spoken, with a timing tag before each
word. Between cues a ~10 ms cue shows the finished line again, followed
by a blank line. Naive concatenation repeats most sentences two or three
times.

The cleaner reads that layout instead of comparing text: from each
rolling cue it keeps only the last line, the one that is new, and it
skips the ~10 ms snapshot cues. No words are matched against other
words, so speech the speaker really repeats ("no no", "in Paris, in
Paris") is kept.

Rolling auto-captions are recognised by the inline word timings
(<00:00:01.234>) in their cue text. Any other track, such as captions
written by a person, keeps every line of every cue, in order.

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
# starts with a dot keeps the space before it (1.4.2).
TEXT_RULES = 2

SNAPSHOT = 0.05  # seconds: a rolling cue this short only repeats a finished line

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


def _rolling(cues: list[Cue]) -> list[str]:
    """The new line of each rolling cue, in order.

    A rolling cue is [line already shown, new line], so only its last
    line is new. A snapshot cue (~10 ms, or ending in a blank line) only
    repeats a finished line and is skipped. A new line that cleans to
    nothing, such as "[Music]", adds nothing.
    """
    return [c.newest for c in cues if c.newest and c.end - c.start > SNAPSHOT]


def vtt_to_text(vtt: str) -> tuple[str, dict]:
    """Return (prose, stats). Stats are for reporting, not control flow."""
    cues = parse_cues(vtt)
    raw = [t for c in cues for t in c.lines]
    kept = _rolling(cues) if any(c.timed for c in cues) else raw
    body = WS.sub(" ", " ".join(kept)).strip()
    body = PUNCT_SPACE.sub(r"\1", body)
    return body, {
        "raw_lines": len(raw),
        "kept_lines": len(kept),
        "words": len(body.split()),
    }
