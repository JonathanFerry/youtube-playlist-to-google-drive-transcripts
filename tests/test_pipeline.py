# ruff: noqa: E402, E701, E702
"""Cases that are easy to get wrong silently."""

import json
import pathlib
import tempfile
from pathlib import Path

from pipeline import clean
from pipeline import format as fmt
from pipeline.manifest import COMPLETED, Entry, Manifest
from tools import audit

fails = []


def check(name, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail and not cond else ''}")
    if not cond:
        fails.append(name)


# empty caption input
body, stats = clean.vtt_to_text("")
check("empty VTT does not crash", body == "" and stats["words"] == 0)

# VTT with only headers
body, _ = clean.vtt_to_text("WEBVTT\nKind: captions\nLanguage: en\n")
check("header-only VTT yields empty", body == "")

# title normalisation must not eat legitimate characters
check("keeps internal underscore", fmt.normalize_title("A_B test") == "A_B test")
check("strips fullwidth colon", fmt.normalize_title("A\uff1aB") == "A:B")
check("collapses whitespace", fmt.normalize_title("  a   b  ") == "a b")

# Titles are taken verbatim from yt-dlp, so a trailing underscore is real.
t = fmt.normalize_title("Episode 5_")
check("trailing underscore preserved", t == "Episode 5_", f"got {t!r}")

# document build with empty body
doc = fmt.build_document("T", "abc12345678", "", "src")
check("empty body still yields a header", "Words: 0" in doc)

# Markdown documents: front matter that survives awkward titles, a heading,
# and a body the shared parser reads back out unchanged.
tricky = 'Debate: Is "X" a #1 Problem? | Part 2'
md = fmt.build_markdown(tricky, "-a_b1234567", "one  two\nthree", fmt.SOURCE_CAPTIONS)
check("markdown starts with front matter", md.startswith("---\nTitle: "))
check("markdown has a heading", f"\n# {tricky}\n" in md)
hdr = fmt.parse_header(md)
check("markdown title round-trips", hdr.get("Title") == tricky, f"got {hdr.get('Title')!r}")
check("markdown video id round-trips", hdr.get("Video ID") == "-a_b1234567")
check("markdown words counted", hdr.get("Words") == "3")
fields, body = fmt.split_document(md)
check("markdown body splits cleanly", body == "one two three", f"got {body!r}")

# A txt document converts to Markdown with nothing lost.
txt = fmt.build_document(tricky, "abc12345678", "alpha beta: gamma", fmt.SOURCE_CAPTIONS)
fields, body = fmt.split_document(txt)
check("txt body splits cleanly", body == "alpha beta: gamma", f"got {body!r}")
check("txt fields parse", fields.get("Video ID") == "abc12345678" and fields.get("Title") == tricky)
conv = fmt.build_markdown(fields["Title"], fields["Video ID"], body, fields["Source"])
check(
    "converted markdown keeps word count",
    fmt.parse_header(conv).get("Words") == fields.get("Words"),
)

# Front matter must be valid YAML, which a title with ": " breaks unless quoted.
try:
    import yaml

    fm = yaml.safe_load(md.split("---\n")[1])
    check("front matter is valid YAML", fm["Title"] == tricky and fm["Video ID"] == "-a_b1234567")
except ImportError:
    pass

# Text with no recognisable header is never mistaken for a transcript.
check("unrecognised text yields nothing", fmt.split_document("just some words") == ({}, ""))

# A video listed twice in a playlist must be processed once, not uploaded twice.
from pipeline.fetch import Video, unique

vids, repeats = unique([Video("a", "A"), Video("b", "B"), Video("a", "A again"), Video("c", "C")])
check(
    "repeated playlist entries dropped",
    [v.video_id for v in vids] == ["a", "b", "c"] and repeats == 1,
)
check("first occurrence kept", vids[0].title == "A")

# audit classify on placeholder titles
r, rec = audit.classify(
    {
        "status": "unavailable",
        "title": "[Private video]",
        "note": "Please sign in. Use --cookies-from-browser",
    }
)
check("private title beats sign-in note", r == "private video" and not rec, f"got {r}")

r, rec = audit.classify(
    {"status": "unavailable", "title": "Real Title", "note": "rate limited: throttling"}
)
check("genuine rate limit still recoverable", r == "rate limited by YouTube" and rec)

# manifest folder mismatch guard
with tempfile.TemporaryDirectory() as d:
    from pipeline import manifest as mm

    old = mm.BASE_DIR
    mm.BASE_DIR = pathlib.Path(d)
    m = Manifest(pathlib.Path(d) / "x.json", "FOLDER_A")
    m.record(Entry(video_id="v", status=COMPLETED))
    m.save()
    try:
        Manifest.load_or_new("FOLDER_B", "x.json")
        check("folder mismatch refuses to run", False, "no SystemExit raised")
    except SystemExit:
        check("folder mismatch refuses to run", True)
    mm.BASE_DIR = old


# ---------------------------------------------------------------- resilience
# The circuit breaker and the retry policy decide whether an eight-hour run
# survives a bad afternoon, so they are worth testing directly.

from googleapiclient.errors import HttpError

import pipeline.resilience as _res
from pipeline.resilience import (
    CircuitBreaker,
    QuotaExhausted,
    is_transient,
    with_retry,
)


class _Resp:
    def __init__(self, status):
        self.status = status
        self.reason = "test"


def _http(status):
    return HttpError(_Resp(status), b'{"error":{"message":"x"}}')


check("429 is transient", is_transient(_http(429)))
check("404 is not transient", not is_transient(_http(404)))

b = CircuitBreaker(consecutive_limit=3, total_limit=10)
for _ in range(20):
    b.record_success()
check("successes never trip the breaker", not b.tripped)
for i in range(3):
    b.record_failure(f"err{i}")
check("three consecutive failures trip it", b.tripped)

b2 = CircuitBreaker(consecutive_limit=3, total_limit=10)
b2.record_failure("a")
b2.record_failure("b")
b2.record_success()
b2.record_failure("c")
check("a success resets the consecutive count", not b2.tripped)

_saved_retry = (_res.MAX_ATTEMPTS, _res.BASE_DELAY)
_res.MAX_ATTEMPTS, _res.BASE_DELAY = 2, 0.01
calls = {"n": 0}


def _always_429():
    calls["n"] += 1
    raise _http(429)


try:
    with_retry(_always_429)
    check("exhausted 429 raises QuotaExhausted", False)
except QuotaExhausted:
    check("exhausted 429 raises QuotaExhausted", calls["n"] == 2)

calls2 = {"n": 0}


def _always_404():
    calls2["n"] += 1
    raise _http(404)


try:
    with_retry(_always_404)
except HttpError:
    pass
check("permanent errors are not retried", calls2["n"] == 1)
_res.MAX_ATTEMPTS, _res.BASE_DELAY = _saved_retry


# ---------------------------------------------------------------- lock
# Two writers on one folder duplicate every document. This is the guard.

import pipeline.lock as _lock_mod
from pipeline.lock import AlreadyRunning, FolderLock, _lock_path

# A private lock directory, so the test never touches (or deletes) a lock
# held by a real run in this checkout.
_lock_tmp = tempfile.TemporaryDirectory()
_saved_lock_dir = _lock_mod.LOCK_DIR
_lock_mod.LOCK_DIR = Path(_lock_tmp.name) / ".locks"

_fid = "TESTFOLDER_UNITTEST"
_lp = _lock_path(_fid)

with FolderLock(_fid, "job-a"):
    check("lock file created", _lp.exists())
check("lock released on exit", not _lp.exists())

with FolderLock(_fid, "job-a"):
    try:
        with FolderLock(_fid, "job-b"):
            check("second instance refused", False)
    except AlreadyRunning:
        check("second instance refused", True)

_lp.write_text(json.dumps({"pid": 999999, "label": "ghost", "started": "then"}))
try:
    with FolderLock(_fid, "job-c"):
        check("stale lock reclaimed, not fatal", True)
except AlreadyRunning:
    check("stale lock reclaimed, not fatal", False)

try:
    with FolderLock(_fid, "job-d"):
        raise RuntimeError("boom")
except RuntimeError:
    pass
check("lock released after an exception", not _lp.exists())
_lock_mod.LOCK_DIR = _saved_lock_dir
_lock_tmp.cleanup()

print()
print("FAILURES:", fails if fails else "none")
# CI reads the exit status, not the printout. Without this a FAIL line
# still left the build green.
raise SystemExit(1 if fails else 0)
