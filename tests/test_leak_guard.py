"""Private files cannot be committed: .gitignore, scripts/leak_guard.py and the pre-commit hook agree."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support import A, txt
from yt2drive.pipeline import format as fmt

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / "scripts" / "leak_guard.py"
spec = importlib.util.spec_from_file_location("leak_guard", GUARD)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

needs_checkout = pytest.mark.skipif(
    not shutil.which("git") or not (ROOT / ".git").exists(), reason="needs a git checkout"
)

# Refused by name, wherever they are and whatever they hold.
PRIVATE = [
    # sign-ins
    "credentials.json",
    "token.json",
    "sub/token-work.json",
    "client_secret_123.apps.json",
    "service-account.json",
    ".env",
    ".env.local",
    ".netrc",
    "keys/id.pem",
    "x.p12",
    # browser cookies, as the usual exporters and browsers name them
    "cookies.txt",
    "www.youtube.com_cookies.txt",
    "youtube-cookies.json",
    "cookies.sqlite",
    "cookies.sqlite-wal",
    "Cookies",
    # job settings
    "config.toml",
    "jobs.toml",
    "jobs.work.toml",
    "old/my-jobs.toml",
    "config.toml.bak",
    "jobs.toml~",
    # manifests and other state
    "manifest.json",
    "sub/talks.json",
    "talks.json.bak",
    ".talks.json.123.tmp",
    ".locks/F.lock",
    "logs/queue.log",
    "nohup.out",
    "ALERT.txt",
    # captions and transcripts
    "export/Talk.md",
    "refresh-backup/Talk.txt",
    ".Talk.md.part",
    "Markdown: Talk",
    "Markdown_ Talk.md",
    "a1234567890.en.vtt",
    "tests/data/real.vtt",
    "talk.srt",
]
# Ignored by .gitignore; the guard knows these by what they hold, since a
# text file of another name could be anything.
IGNORED_ONLY = ["Talk.txt", "out/Talk.txt", "Talk.md", "transcripts/Talk.md", "docs/sub/Talk.md"]
PUBLIC = [
    "README.md",
    "CHANGELOG.md",
    "docs/usage.md",
    "requirements.txt",
    "pyproject.toml",
    "config.example.toml",
    "jobs.example.toml",
    ".env.example",
    "tests/data/rolling_auto.vtt",
    "yt2drive/pipeline/auth.py",
]


def git(*args, cwd=ROOT, check=True, **kwargs):
    # Only this repository's rules: not the ones of whoever runs the tests.
    settings = ("user.name=x", "user.email=x@example.com", "commit.gpgsign=false")
    given = [
        part for s in (*settings, "tag.gpgsign=false", "core.excludesFile=") for part in ("-c", s)
    ]
    return subprocess.run(
        ["git", *given, *args], cwd=cwd, check=check, capture_output=True, text=True, **kwargs
    )


def ignored(name):
    return git("check-ignore", "-q", "--no-index", name, check=False).returncode == 0


@needs_checkout
@pytest.mark.parametrize("name", PRIVATE + IGNORED_ONLY)
def test_private_files_are_ignored(name):
    assert ignored(name)


@pytest.mark.parametrize("name", PRIVATE)
def test_private_files_are_refused_when_forced(name):
    assert guard.private_name(name)


@needs_checkout
@pytest.mark.parametrize("name", PUBLIC)
def test_project_files_are_neither_ignored_nor_refused(name):
    assert not ignored(name)
    assert not guard.private_name(name)


@needs_checkout
def test_no_tracked_file_is_ignored():
    # A tracked file that is ignored shows no warning when it is changed.
    assert git("ls-files", "-ci", "--exclude-standard").stdout == ""


def kinds(text, name="", words=()):
    return [kind for _, kind in guard.problems(text.encode(), list(words), name)]


def test_secrets_are_found():
    # Put together here so that this file does not trip the guard itself.
    for text, kind in (
        ("GOCSPX" + "-" + "a" * 24, "Google client secret"),
        ("ya29" + "." + "a" * 30, "Google sign-in token"),
        ('"refresh_token": "1/' + "/0" + "a" * 40, "Google sign-in token"),
        ("1234567890-" + "a" * 32 + ".apps.google" + "usercontent.com", "Google client id"),
        ("AI" + "za" + "a" * 35, "API key"),
        ("ghp" + "_" + "a" * 36, "GitHub token"),
        ("-----BEGIN " + "PRIVATE KEY-----", "private key"),
        ("/Us" + "ers/somebody/x", "home folder"),
        ("someone" + "@" + "gmail.com", "email address"),
        (".youtube.com\tTRUE" + "\t/\tTRUE\t1790000000\tSID\tx", "browser cookie"),
        ("list=" + "PL" + "a1B2" * 8, "playlist ID"),
        ('folder_id = "' + "1" + "aB3d" * 8 + '"', "Drive ID"),
    ):
        assert kind in kinds(f"some text {text}" if "cookie" not in kind else text), kind
    assert kinds("The Fund says", words=["fund"]) == ["private word"]
    assert kinds("a\0b") == ["binary file"]


def test_transcripts_cookies_and_manifests_are_known_by_what_they_hold():
    transcript = txt("Talk", A)
    for text, kind in (
        (transcript, "transcript"),
        ("\ufeff" + transcript.replace("\n", "\r\n"), "transcript"),  # as Drive exports it
        (txt("Talk", A, builder=fmt.build_markdown), "transcript"),
        ("WEB" + "VTT\n\n00:00.000 --> 00:01.000\nHi", "captions"),
        ("# Netscape " + "HTTP Cookie File\n", "browser cookies"),
        ('{"folder_id": "F", "entries": {"a": {"drive_file_id": "f"}}}', "manifest"),
    ):
        assert kinds(text, "notes.md") == [kind], kind


def test_examples_are_let_through():
    for text in (
        "me@example.com, Other@Example.com, x@users.noreply.github.com",
        "https://user@www.youtube.com/watch?v=x",
        "https://www.youtube.com/playlist?list=YOUR_PLAYLIST_ID",
        'folder_id = "YOUR_FOLDER_ID"',
        "```text\nTitle: T\nVideo ID: x\n```",  # the format, shown in the docs
    ):
        assert kinds(text, "docs/usage.md") == [], text


@pytest.fixture
def repo(tmp_path):
    """A new repository with this one's ignore rules, guard and hook."""
    git("init", "-q", cwd=tmp_path)
    for name in (".gitignore", ".githooks/pre-commit", "scripts/leak_guard.py"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        shutil.copy(ROOT / name, tmp_path / name)
    git("add", ".", cwd=tmp_path)
    git("commit", "-qm", "start", cwd=tmp_path)
    return tmp_path


def run_guard(repo, *args, **env):
    who = {
        f"GIT_{role}_{part}": value
        for role in ("AUTHOR", "COMMITTER")
        for part, value in (("NAME", "x"), ("EMAIL", "x@example.com"))
    }
    return subprocess.run(
        [sys.executable, "-I", str(repo / "scripts" / "leak_guard.py"), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, **who, **env},
    )


@needs_checkout
def test_git_add_everything_leaves_private_files_out(repo):
    names = [n for n in PRIVATE + IGNORED_ONLY if ":" not in n]  # Windows allows no colon
    # On a disk that ignores case, Cookies and cookies are one file.
    for name in names:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("private", encoding="utf-8")
    git("add", "--all", cwd=repo)
    assert git("diff", "--cached", "--name-only", cwd=repo).stdout == ""


@needs_checkout
def test_a_forced_private_file_is_refused_without_showing_it(repo):
    address = "someone" + "@" + "gmail.com"
    (repo / "jobs.toml").write_text(f'email = "{address}"\n', encoding="utf-8")
    git("add", "-f", "jobs.toml", cwd=repo)
    done = run_guard(repo, "--staged")
    assert done.returncode == 1, done.stderr
    assert "jobs.toml: a kind of file that must stay private" in done.stdout
    assert "jobs.toml, line 1: email address" in done.stdout
    assert address not in done.stdout


@needs_checkout
def test_the_authors_address_is_checked_and_a_missing_one_hides_nothing(repo):
    (repo / "token.json").write_text("{}", encoding="utf-8")
    git("add", "-f", "token.json", cwd=repo)
    address = "someone" + "@" + "gmail.com"
    done = run_guard(repo, "--staged", GIT_AUTHOR_EMAIL=address)
    assert "your git identity (GIT_AUTHOR_IDENT" in done.stdout
    assert address not in done.stdout
    # No name set, as on a new computer: git refuses the commit itself.
    done = run_guard(repo, "--staged", GIT_AUTHOR_NAME="", GIT_COMMITTER_NAME="")
    assert (done.returncode, done.stderr) == (1, "")
    assert "token.json: a kind of file" in done.stdout


@needs_checkout
def test_what_is_staged_is_checked_not_what_is_on_disk(repo):
    notes = repo / "notes.py"
    notes.write_text("/Us" + "ers/somebody/x", encoding="utf-8")
    git("add", "notes.py", cwd=repo)
    notes.write_text("clean", encoding="utf-8")
    assert "notes.py, line 1: home folder" in run_guard(repo, "--staged").stdout
    git("add", "notes.py", cwd=repo)
    done = run_guard(repo, "--staged")
    assert (done.returncode, done.stderr) == (0, "")


@needs_checkout
def test_history_finds_files_messages_and_tags_that_are_no_longer_there(repo):
    address = "someone" + "@" + "gmail.com"
    (repo / "talk.txt").write_text(txt("Talk", A), encoding="utf-8")
    (repo / "token.json").write_text("{}", encoding="utf-8")
    git("add", "-f", ".", cwd=repo)
    git("commit", "-qm", f"for {address}", cwd=repo)
    git("rm", "-q", "talk.txt", "token.json", cwd=repo)
    git("commit", "-qm", "remove", cwd=repo)
    git("tag", "-a", "v1", "-m", address, cwd=repo)
    assert run_guard(repo).returncode == 0  # the files as they are now
    done = run_guard(repo, "--history")
    assert done.returncode == 1, done.stderr
    for part in (
        "token.json: a kind of file that must stay private",
        "line 1: transcript",
        ": email address",
        "tags, line",
    ):
        assert part in done.stdout, part


@needs_checkout
@pytest.mark.skipif(os.name != "posix", reason="run through sh")
def test_the_hook_stops_the_commit(repo):
    git("config", "core.hooksPath", ".githooks", cwd=repo)
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    env = {**os.environ, "PATH": path}
    (repo / "cookies.txt").write_text("x", encoding="utf-8")
    git("add", "-f", "cookies.txt", cwd=repo)
    refused = git("commit", "-m", "oops", cwd=repo, check=False, env=env)
    assert refused.returncode != 0
    assert "cookies.txt: a kind of file that must stay private" in refused.stdout + refused.stderr
    git("rm", "-q", "--cached", "cookies.txt", cwd=repo)
    (repo / "fine.py").write_text("x = 1\n", encoding="utf-8")
    git("add", "fine.py", cwd=repo)
    git("commit", "-qm", "fine", cwd=repo, env=env)


@needs_checkout
def test_this_repository_is_clean():
    done = subprocess.run(
        [sys.executable, "-I", str(GUARD)], cwd=ROOT, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stdout + done.stderr
