"""
clean.py - WebVTT to clean prose.

YouTube's automatic captions roll: each cue repeats the line shown in the
previous cue and adds the new words, so naive concatenation repeats most
sentences two or three times. The cleaner removes that repetition and
nothing else.

The file is parsed into cues first, with their timing. Text is only ever
compared with text from a cue that overlaps or immediately follows it in
time, and only on whole words:

  1. repeat        - a line already shown in an adjacent cue is dropped
  2. contained     - a line whose words all appear, in order, inside an
                     adjacent cue's line is dropped
  3. extended      - a line that contains an adjacent cue's line, in
                     order, replaces it (the line grew)
  4. overlap       - when a line begins with the last two or more words of
                     the previous adjacent line, only the new words are
                     added ("We took the train" + "the train to Rome." ->
                     "We took the train to Rome.")

Only YouTube's rolling auto-captions are de-duplicated. They are
recognised by the inline word timings (<00:00:01.234>) in their cue
text. Any other track, such as captions written by a person, keeps every
cue in order.

Because the checks need adjacency in time, a speaker who repeats
themselves later, a one-word answer ("No"), or a number spoken on its own
("42") is kept. Lines are compared on word boundaries, so "No" is never
found inside "Nobody". Cue identifiers (the optional line before a
timing line) are not text and are dropped; a number inside a cue's text
is speech and is kept.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

WINDOW = 12  # how many recent output lines are compared
ADJACENT = 0.5  # seconds: cues this close count as adjacent
MIN_OVERLAP_WORDS = 2  # overlap merges need at least this many shared words

TIMING_TAG = re.compile(r"<\d{2}:\d{2}:\d{2}\.\d{3}>|<\d{2}:\d{2}\.\d{3}>")
ANY_TAG = re.compile(r"<[^>]+>")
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
PUNCT_SPACE = re.compile(r"\s+([,.!?;:])")
EDGE_PUNCT = re.compile(r"^[^\w]+|[^\w]+$", re.UNICODE)


@dataclass
class Cue:
    start: float
    end: float
    lines: list[str] = field(default_factory=list)
    timed: bool = False  # raw text carried inline word timings


def _seconds(h, m, s, ms) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def _clean_line(raw: str) -> str:
    s = TIMING_TAG.sub("", raw)
    s = ANY_TAG.sub("", s)
    s = html.unescape(s)
    s = NONSPEECH.sub("", s)
    s = SPEAKER_MARK.sub("", s)
    s = TURN_MARK.sub("", s)
    s = WS.sub(" ", s).strip()
    return PUNCT_SPACE.sub(r"\1", s)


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
            return Cue(start, end, text, any(TIMING_TAG.search(t) for t in raw))
    return None


def _words(line: str) -> list[str]:
    """Lowercased words with edge punctuation removed, for comparison."""
    return [w for w in (EDGE_PUNCT.sub("", t.lower()) for t in line.split()) if w]


def _contains(outer: list[str], inner: list[str]) -> bool:
    n = len(inner)
    return n > 0 and any(outer[i : i + n] == inner for i in range(len(outer) - n + 1))


@dataclass
class _Line:
    text: str
    words: list[str]
    last_end: float


def _dedup(cues: list[Cue]) -> list[str]:
    out: list[_Line] = []
    for cue in cues:
        for text in cue.lines:
            words = _words(text)
            if not words:
                continue
            recent = [ln for ln in out[-WINDOW:] if ln.last_end >= cue.start - ADJACENT]

            # 1 and 2: already shown, or wholly inside an adjacent line.
            match = next(
                (ln for ln in reversed(recent) if ln.words == words or _contains(ln.words, words)),
                None,
            )
            if match is not None:
                match.last_end = max(match.last_end, cue.end)
                continue

            # 3: the line grew; the longer version replaces the shorter.
            grown = next((ln for ln in reversed(recent) if _contains(words, ln.words)), None)
            if grown is not None:
                grown.text, grown.words = text, words
                grown.last_end = max(grown.last_end, cue.end)
                continue

            # 4: rolling overlap with the previous adjacent line.
            if recent and recent[-1] is out[-1]:
                prev = out[-1]
                k = _overlap(prev.words, words)
                if k:
                    prev.text = prev.text + " " + _drop_words(text, k)
                    prev.words = prev.words + words[k:]
                    prev.last_end = max(prev.last_end, cue.end)
                    continue

            out.append(_Line(text, words, cue.end))
    return [ln.text for ln in out]


def _drop_words(text: str, k: int) -> str:
    """The text after its first k comparable words, original spelling kept."""
    tokens = text.split()
    seen = 0
    for i, tok in enumerate(tokens):
        if EDGE_PUNCT.sub("", tok.lower()):
            seen += 1
            if seen == k:
                return " ".join(tokens[i + 1 :])
    return ""


def _overlap(prev: list[str], new: list[str]) -> int:
    """Number of leading words of `new` that repeat the end of `prev`."""
    for k in range(min(len(prev), len(new) - 1), MIN_OVERLAP_WORDS - 1, -1):
        if prev[-k:] == new[:k]:
            return k
    return 0


def vtt_to_text(vtt: str) -> tuple[str, dict]:
    """Return (prose, stats). Stats are for reporting, not control flow."""
    cues = parse_cues(vtt)
    raw = [t for c in cues for t in c.lines]
    kept = _dedup(cues) if any(c.timed for c in cues) else raw
    body = WS.sub(" ", " ".join(kept)).strip()
    body = PUNCT_SPACE.sub(r"\1", body)
    return body, {
        "raw_lines": len(raw),
        "kept_lines": len(kept),
        "words": len(body.split()),
    }
