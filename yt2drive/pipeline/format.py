"""
format.py - the transcript format.

Every write path (new documents, renames, header updates) builds its
text here, so the header layout is defined in one module.

Header:
    Title: ...
    Video ID: ...
    URL: https://www.youtube.com/watch?v=...
    Words: N
    Source: ...
    ------------------------------------------------------------
    <body as one flowing paragraph, no hard wrapping>

Body is never hard-wrapped. Fixed-width wrapping turns every line into
its own paragraph on import to Google Docs.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata

DELIMITER = "-" * 60
SOURCE_CAPTIONS = "YouTube captions via yt-dlp"
# A YouTube video ID: 11 characters from the URL-safe base64 alphabet.
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


# Download tools substitute fullwidth Unicode homoglyphs for characters
# that are illegal in filenames, rather than stripping them. Map them back
# so titles match the source and sort predictably.
HOMOGLYPHS = {
    "\uff1a": ":",  # ：
    "\uff1f": "?",  # ？
    "\uff0f": "/",  # ／
    "\uff3c": "\\",  # ＼
    "\uff5c": "|",  # ｜
    "\uff1c": "<",  # ＜
    "\uff1e": ">",  # ＞
    "\uff0a": "*",  # ＊
    "\uff02": '"',  # ＂
}

WS = re.compile(r"\s+")


def normalize_title(title: str) -> str:
    """Canonical form for both the Drive filename and the header Title."""
    text = unicodedata.normalize("NFC", title)
    for bad, good in HOMOGLYPHS.items():
        text = text.replace(bad, good)
    text = WS.sub(" ", text).strip()
    return text


def build_document(title: str, video_id: str, body: str, source: str) -> str:
    """Assemble the full plain-text document."""
    clean_title = normalize_title(title)
    flowing = WS.sub(" ", body).strip()
    words = len(flowing.split())

    header = [
        f"Title: {clean_title}",
        f"Video ID: {video_id}",
        f"URL: https://www.youtube.com/watch?v={video_id}",
        f"Words: {words}",
        f"Source: {source}",
        DELIMITER,
    ]
    return "\n".join(header) + "\n" + flowing + "\n"


# Markdown documents carry the same five fields as YAML front matter, with
# the same key names, so one parser reads both formats. String values are
# written as JSON strings, which are valid YAML double-quoted scalars: a
# title such as "Debate: Is X?" would otherwise break a YAML reader.
FRONT_MATTER = "---"


def _q(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def build_markdown(title: str, video_id: str, body: str, source: str) -> str:
    """Assemble a Markdown document: front matter, a heading, the body."""
    clean_title = normalize_title(title)
    flowing = WS.sub(" ", body).strip()
    words = len(flowing.split())

    header = [
        FRONT_MATTER,
        f"Title: {_q(clean_title)}",
        f"Video ID: {_q(video_id)}",
        f"URL: {_q('https://www.youtube.com/watch?v=' + video_id)}",
        f"Words: {words}",
        f"Source: {_q(source)}",
        FRONT_MATTER,
        "",
        f"# {clean_title}",
        "",
    ]
    return "\n".join(header) + "\n" + flowing + "\n"


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def parse_header(text: str) -> dict:
    """Read a header back out of an existing document, txt or Markdown."""
    fields = {}
    lines = text.lstrip("\ufeff").splitlines()
    in_front = bool(lines) and lines[0].strip() == FRONT_MATTER
    for line in lines[1:] if in_front else lines:
        if line.startswith(DELIMITER[:20]):
            break
        if in_front and line.strip() == FRONT_MATTER:
            break
        if ": " in line:
            key, _, value = line.partition(": ")
            # Only Markdown front matter quotes its values; a plain-text
            # title may itself begin and end with a quotation mark.
            fields[key.strip()] = _unquote(value) if in_front else value.strip()
    return fields


def retitle(text: str, title: str) -> str | None:
    """text with its header title set to title, or None if it has no Title line.

    Only the Title line (and, in Markdown, the heading under the front
    matter) changes. Every other byte, including fields added by hand, is
    kept.
    """
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not split_document(text)[0]:
        return None
    clean = normalize_title(title)
    lines = text.split("\n")
    in_front = lines[0].strip() == FRONT_MATTER
    for i in range(1 if in_front else 0, len(lines)):
        if lines[i].startswith(DELIMITER[:20]) or (in_front and lines[i].strip() == FRONT_MATTER):
            return None
        if lines[i].startswith("Title: "):
            lines[i] = f"Title: {_q(clean) if in_front else clean}"
            break
    else:
        return None
    if in_front:
        try:
            close = lines.index(FRONT_MATTER, 1)
        except ValueError:
            return None
        heading = next((i for i in range(close + 1, len(lines)) if lines[i].strip()), None)
        if heading is not None and lines[heading].startswith("# "):
            lines[heading] = f"# {clean}"
    return "\n".join(lines)


def split_document(text: str) -> tuple[dict, str]:
    """A document's header fields and its body, whichever format it is.

    Returns ({}, "") when the text has neither header shape, so a caller
    never mistakes an unrecognised file for an empty transcript.
    """
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    lines = text.split("\n")
    if lines and lines[0].strip() == FRONT_MATTER:
        try:
            end = lines.index(FRONT_MATTER, 1)
        except ValueError:
            return {}, ""
        rest = lines[end + 1 :]
        while rest and not rest[0].strip():
            rest.pop(0)
        if rest and rest[0].startswith("# "):
            rest.pop(0)
    else:
        try:
            end = next(i for i, line in enumerate(lines) if line.startswith(DELIMITER[:20]))
        except StopIteration:
            return {}, ""
        rest = lines[end + 1 :]
    fields = parse_header(text)
    if not fields.get("Title") and not fields.get("Video ID"):
        return {}, ""
    return fields, WS.sub(" ", "\n".join(rest)).strip()


def body_checksum(body: str) -> str:
    """SHA-256 of a transcript's words, single-spaced: the same for the text
    that is uploaded and for the body split_document reads back, in either
    file format."""
    return hashlib.sha256(WS.sub(" ", body).strip().encode("utf-8")).hexdigest()


def raw_checksum(text: str) -> str:
    """SHA-256 of a caption file exactly as it was downloaded."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def transcript_header(text: str) -> dict:
    """The header of a transcript in this tool's format, or {} for any other text.

    It must have the whole header shape (the delimiter line, or closed
    front matter), a Title and a well-formed Video ID. A notes file that
    merely has a "Title:" line is not a transcript.
    """
    fields, _ = split_document(text)
    if not fields.get("Title", "").strip():
        return {}
    if not VIDEO_ID.fullmatch(fields.get("Video ID", "").strip()):
        return {}
    return fields


# Typography, applied at upload so no repair pass is ever needed.
#
# Converting plain text to a Google Doc applies the default NORMAL_TEXT
# style, which carries 1.15 line spacing and space after each paragraph.
# Setting font and size alone leaves both in place, which is why manually
# reformatted documents end up looking loosely spaced. All four properties
# have to be set together.
FONT_FAMILY = "Times New Roman"
FONT_SIZE_PT = 12
LINE_SPACING = 100  # percent; 100 = single
SPACE_ABOVE_PT = 0
SPACE_BELOW_PT = 0


def typography_requests(end_index: int) -> list[dict]:
    """Docs API requests to normalise typography across a whole document.

    Colour is CLEARED rather than set. Listing a property in the fields
    mask while omitting it from textStyle resets it to the inherited
    default, so the colour picker shows default black and the highlight
    picker shows None, rather than an explicit value that merely looks
    identical. Apps Script cannot do this; the raw API can.
    """
    span = {"startIndex": 1, "endIndex": end_index}
    return [
        {
            "updateTextStyle": {
                "range": span,
                "textStyle": {
                    "weightedFontFamily": {"fontFamily": FONT_FAMILY},
                    "fontSize": {"magnitude": FONT_SIZE_PT, "unit": "PT"},
                },
                # foregroundColor and backgroundColor are named but unset,
                # which clears them.
                "fields": "weightedFontFamily,fontSize,foregroundColor,backgroundColor",
            }
        },
        {
            "updateParagraphStyle": {
                "range": span,
                "paragraphStyle": {
                    "lineSpacing": LINE_SPACING,
                    "spaceAbove": {"magnitude": SPACE_ABOVE_PT, "unit": "PT"},
                    "spaceBelow": {"magnitude": SPACE_BELOW_PT, "unit": "PT"},
                },
                "fields": "lineSpacing,spaceAbove,spaceBelow",
            }
        },
    ]
