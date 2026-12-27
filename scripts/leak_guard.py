"""Refuse private data in the repository: sign-ins, browser cookies, job settings and transcripts.

    python scripts/leak_guard.py            # the files git tracks
    python scripts/leak_guard.py --staged   # what the next commit would add (.githooks/pre-commit)
    python scripts/leak_guard.py --history  # and every version of every file, message and tag

It prints where a problem is and what kind, never the text itself. Extra words to look for, one per
line, can be kept outside the repository in a file named by YT2DRIVE_PRIVATE_WORDS.
Standard library only, so the hook runs without the project installed.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

# Kinds of file that are private whatever they hold. .gitignore ignores the
# same ones (tests/test_leak_guard.py keeps the two in step).
NAMES = re.compile(
    r"(^|/)("
    r"(?!pyproject\.toml$|[^/]*\.example\.toml$)[^/]*\.toml(\.bak|~)?|"
    r"[^/]*\.json(\.[^/]*)?|"
    r"(?!\.env\.example$)\.env(\.[^/]*)?|\.netrc|[^/]*\.(pem|p12|key)|"
    r"cookies|[^/]*cookies[^/]*\.(txt|sqlite[^/]*)|"
    r"[^/]*\.(srt|srv[123]|ttml|log|part)|nohup\.out|ALERT\.txt|"
    r"Markdown[:_][^/]*|(\.locks|logs|export|refresh-backup)/.*"
    r")$",
    re.I,
)
CAPTION_FIXTURE = "tests/data/rolling_auto.vtt"  # made by tests/data/make_rolling.py
CAPTIONS = re.compile(r"\.vtt$", re.I)
SECRETS = {
    "Google client secret": r"GOCSPX-[\w-]{20,}",
    "Google sign-in token": r"\bya29\.[\w-]{20,}|\b1//0[\w-]{30,}",
    "Google client id": r"\b\d{9,}-[a-z0-9]{20,}\.apps\.googleusercontent\.com",
    "API key": r"\bsk-[\w-]{20,}|\bAIza[\w-]{30,}|\bAKIA[A-Z0-9]{16}\b",
    "GitHub token": r"\bgh[pousr]_\w{30,}|\bgithub_pat_\w{30,}",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "home folder": r"(?:/Users/|/home/|[A-Z]:\\Users\\)(?!runner\b)[A-Za-z][\w.-]+",
    "browser cookie": r"^(?:#HttpOnly_)?[\w.-]+\t(?:TRUE|FALSE)\t/[^\t]*\t(?:TRUE|FALSE)\t\d+\t",
    "playlist ID": r"\b(?:PL|UU|FL|OLAK5uy_)(?=[\w-]*\d)[\w-]{30,}",
    "Drive ID": r"(?<![\w-])1(?=[\w-]*[A-Z])(?=[\w-]*[a-z])[\w-]{32}(?![\w-])",
}
# What a whole file is, told by how it starts, whatever it is called.
CONTENTS = {
    "transcript": r"\A\ufeff?(?:---\s*\n)?Title: [^\n]*\n(?:[^\n]*\n){0,6}?Video ID: ",
    "captions": r"\A\ufeff?WEBVTT",
    "browser cookies": r"\A\ufeff?# (?:Netscape )?HTTP Cookie File",
    "manifest": r'\A\ufeff?\s*\{[\s\S]*"drive_file_id"',
}
# The name before the @ of a web address (https://user@host) is not an email.
ADDRESS = re.compile(r"(?<!//)\b[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")
# Reserved for examples, plus GitHub's own and those in commit trailers.
MADE_UP = re.compile(r"(^|\.)(example|example\.(com|org|net)|github\.com|anthropic\.com)$", re.I)
MADE_UP_ID = "1AbC-dEf_GhIjKlMnOpQrStUvWxYz0123"  # the tests' sample of a Drive ID's shape


def git(*args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(["git", *args], input=data, capture_output=True, check=True).stdout


def private_name(name: str) -> bool:
    return bool(NAMES.search(name) or (CAPTIONS.search(name) and name != CAPTION_FIXTURE))


def problems(data: bytes, words: list[str], name: str = "") -> list[tuple[int, str]]:
    """Line numbers and kinds. Never the match."""
    if b"\0" in data[:8000]:
        return [(0, "binary file")]
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    out = [
        (1, kind)
        for kind, p in CONTENTS.items()
        if re.search(p, text) and not (kind == "captions" and name == CAPTION_FIXTURE)
    ]
    for n, line in enumerate(text.replace(MADE_UP_ID, "").splitlines(), start=1):
        out += [(n, kind) for kind, p in SECRETS.items() if re.search(p, line)]
        out += [(n, "email address") for m in ADDRESS.finditer(line) if not MADE_UP.search(m[1])]
        out += [(n, "private word") for w in words if w.lower() in line.lower()]
    return out


def listed(*args: str) -> list[str]:
    return [n for n in git(*args, "-z").decode("utf-8", "surrogateescape").split("\0") if n]


def tracked() -> list[tuple[str, str, bytes]]:
    """(name, where to say it is, content) of each tracked file, as it is on disk."""
    out = []
    for n in listed("ls-files"):
        if os.path.isfile(n):
            with open(n, "rb") as fh:
                out.append((n, n, fh.read()))
    return out


def staged() -> list[tuple[str, str, bytes]]:
    """Each file the next commit would add or change, as staged, and who it would name as author."""
    names = listed("diff", "--cached", "--name-only", "--diff-filter=d")
    out = [(n, n, git("cat-file", "blob", f":{n}")) for n in names]
    for who in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        try:
            said = git("var", who)
        except subprocess.CalledProcessError:
            continue  # no name or address is set: git refuses the commit itself
        out.append(("", f"your git identity ({who}; see git config user.email)", said))
    return out


def history() -> list[tuple[str, str, bytes]]:
    """Every file version once, plus every commit's message and author, and the tags."""
    names: dict[str, str] = {}
    for line in git("rev-list", "--all", "--objects").decode("utf-8", "replace").splitlines():
        sha, _, name = line.partition(" ")
        if name:
            names.setdefault(sha, name)
    out = []
    stream = git("cat-file", "--batch", data="\n".join(names).encode() + b"\n") if names else b""
    at = 0
    while at < len(stream):
        end = stream.index(b"\n", at)
        sha, kind, size = stream[at:end].decode().split()
        if kind == "blob":
            data = stream[end + 1 : end + 1 + int(size)]
            out.append((names[sha], f"{names[sha]} ({sha[:9]})", data))
        at = end + int(size) + 2
    for sha in git("rev-list", "--all").decode().split():
        said = git("show", "-s", "--format=%an %ae%n%cn %ce%n%B", sha)
        out.append(("", f"commit {sha[:9]}", said))
    tags = "--format=%(refname) %(taggername) %(taggeremail)%0a%(contents)"
    out.append(("", "tags", git("for-each-ref", tags, "refs/tags")))
    return out


def every_name() -> set[str]:
    """Every path in every commit. A file that was renamed later has more than one."""
    log = git("log", "--all", "-m", "--root", "--name-only", "--format=", "-z")
    return {n.strip("\n") for n in log.decode("utf-8", "replace").split("\0") if n.strip("\n")}


def main() -> int:
    ap = argparse.ArgumentParser(description="Refuse private data in the repository.")
    which = ap.add_mutually_exclusive_group()
    which.add_argument("--staged", action="store_true", help="only what the next commit would add")
    which.add_argument("--history", action="store_true", help="also check every earlier version")
    a = ap.parse_args()
    words: list[str] = []
    if path := os.environ.get("YT2DRIVE_PRIVATE_WORDS"):
        with open(path, encoding="utf-8") as fh:
            words = [w.strip() for w in fh if w.strip()]
    os.chdir(git("rev-parse", "--show-toplevel").decode().strip())
    items = staged() if a.staged else tracked() + (history() if a.history else [])
    names = {name for name, _, _ in items if name} | (every_name() if a.history else set())
    found = 0
    for n, name in enumerate(sorted(names), start=1):
        in_name = problems(name.encode("utf-8", "replace"), words)
        # A name that is itself private is given by its place, never shown.
        shown = f"file name {n} of {len(names)} in A-Z order" if in_name else name
        for _, kind in in_name:
            found += 1
            print(f"{shown}: {kind}")
        if private_name(name):
            found += 1
            print(f"{shown}: a kind of file that must stay private")
    for name, where, data in items:
        for line, kind in problems(data, words, name):
            found += 1
            print(f"{where}, line {line}: {kind}")
    print(f"Checked {len(items)} files and versions: {found or 'no'} problems")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
