"""yt2drive audit --verify: each transcript in Drive checked against its manifest entry, reading only."""

from __future__ import annotations

import copy
import json

from tests.fakes import FakeDrive
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline.drive import APP_VIDEO_KEY, DOC_MIME
from yt2drive.tools import audit

A, B, C = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"
BODY = "so today we are going to talk about how the archive keeps track of videos"
MD = "text/markdown"


def entry(fid, words=15, checksum=True, status="completed"):
    e = {"status": status, "drive_file_id": fid, "title": "Talk", "word_count": words}
    if checksum:
        e["text_sha256"] = fmt.body_checksum(BODY)
    return e


def folder(*files):
    d = FakeDrive()
    ids = [d.add(name, content, mime, props=props) for name, content, mime, props in files]
    return d, ids


def doc(vid, body=BODY):
    return fmt.build_markdown("Talk", vid, body, fmt.SOURCE_CAPTIONS)


def check(d, entries):
    before = copy.deepcopy(d.store)
    checked, problems = audit.verify(d, {"folder_id": "F", "entries": entries})
    assert d.store == before and d.creates == 0 and not d.trashed  # read only
    return checked, problems


def test_a_sound_folder_has_no_problems():
    d, (f1, f2) = folder(
        ("Talk.md", doc(A), MD, {APP_VIDEO_KEY: A}),
        ("Talk.txt", fmt.build_document("Talk", B, BODY, fmt.SOURCE_CAPTIONS), "text/plain", {}),
    )
    assert check(d, {A: entry(f1), B: entry(f2, checksum=False)}) == (2, [])


def test_each_kind_of_damage_is_reported():
    d, ids = folder(
        ("1.md", doc(A), MD, {}),  # sound
        ("2.md", doc(C), MD, {}),  # header names another video
        ("3.md", doc(A, BODY.replace("archive", "library")), MD, {}),  # words changed since
        ("4.md", "", MD, {}),  # empty
        ("5.md", "notes I typed\n", MD, {}),  # replaced by another file
        ("6.md", doc(A).replace("Words: 15", "Words: 99"), MD, {}),  # header count wrong
        ("7.md", doc(A), MD, {APP_VIDEO_KEY: "ddddddddddd"}),  # in the folder, no entry
    )
    entries = {
        "v" * 11: entry(ids[0]),
        B: entry(ids[1]),
        "w" * 11: entry(ids[2]),
        "x" * 11: entry(ids[3]),
        "y" * 11: entry(ids[4]),
        "z" * 11: entry(ids[5], words=16),
        "u" * 11: entry("gone"),
    }
    _, problems = check(d, entries)
    got = {(k, why) for k, _, why in problems}
    assert ("v" * 11, f"its header names another video ({A})") in got
    assert (B, f"its header names another video ({C})") in got
    assert ("w" * 11, "its words are not the ones it was made with (changed since)") in got
    assert ("x" * 11, "empty file") in got
    assert ("y" * 11, "no header of this tool's: changed or replaced") in got
    assert ("z" * 11, "its header says 99 words, it has 15") in got
    assert ("z" * 11, "the manifest says 16 words, it has 15") in got
    assert ("u" * 11, "missing from Drive (or not visible to this account)") in got
    assert ("ddddddddddd", "in the folder, but no entry names it") in got


def test_trashed_and_moved_files_are_named_as_such():
    d, (f1, f2) = folder(("1.md", doc(A), MD, {}), ("2.md", doc(B), MD, {}))
    d.store[f1]["trashed"] = True
    d.store[f2]["parents"] = ["ELSEWHERE"]
    _, problems = check(d, {A: entry(f1), B: entry(f2)})
    assert {why for _, _, why in problems} == {"in Drive's Trash", "moved out of the folder"}


def test_two_entries_naming_one_file_are_reported():
    d, (f1,) = folder(("1.md", doc(A), MD, {}))
    _, problems = check(d, {A: entry(f1), B: entry(f1)})
    assert (f1, "", f"named by 2 entries: {A}, {B}") in problems


def test_google_docs_are_not_compared_by_checksum():
    # Styling a Doc may curl its quotation marks; its words are still counted.
    d, (f1,) = folder(("Talk", fmt.build_document("Talk", A, BODY + " ok", "x"), DOC_MIME, {}))
    _, problems = check(d, {A: entry(f1)})
    assert [why for _, _, why in problems] == ["the manifest says 15 words, it has 16"]


def test_only_completed_entries_are_checked():
    d, (f1,) = folder(("1.md", doc(A), MD, {}))
    checked, problems = check(d, {A: entry(f1), B: {"status": "no_captions"}})
    assert (checked, problems) == (1, [])


def test_a_manifest_without_a_folder_says_so():
    assert audit.verify(FakeDrive(), {"entries": {}}) == (
        0,
        [("", "", "the manifest names no Drive folder")],
    )


def txt(vid, body=BODY):
    return fmt.build_document("Talk", vid, body, fmt.SOURCE_CAPTIONS)


def problems_of(*texts):
    """Each text checked as the file of video A, alone in its folder: [sorted problems, per text]."""
    out = []
    for text in texts:
        d, (fid,) = folder(("Talk.md", text, MD, {}))
        _, problems = check(d, {A: entry(fid)})
        out.append(sorted(why for _, _, why in problems))
    return out


def test_header_fields_match_what_the_tool_writes():
    for text in (doc(A), txt(A)):
        assert tuple(fmt.split_document(text)[0]) == audit.HEADER_FIELDS


def test_a_header_missing_a_field_is_reported():
    md, plain = doc(A), txt(A)
    got = problems_of(
        md.replace("Words: 15\n", ""),
        md.replace('Source: "YouTube captions via yt-dlp"\n', ""),
        md.replace('URL: "https://www.youtube.com/watch?v=aaaaaaaaaaa"\n', ""),
        md.replace('Title: "Talk"\n', 'Title: ""\n'),
        plain.replace("Words: 15\n", "").replace("Source: YouTube captions via yt-dlp\n", ""),
        md,
    )
    assert got == [
        ["its header has no Words"],
        ["its header has no Source"],
        ["its header has no URL"],
        ["its header has no Title"],
        ["its header has no Words, Source"],
        [],
    ]


def test_a_header_without_a_video_id_says_so_once():
    d, (f1,) = folder(("1.md", doc(A).replace('Video ID: "aaaaaaaaaaa"\n', ""), MD, {}))
    _, problems = check(d, {A: entry(f1)})
    assert [why for _, _, why in problems] == ["its header has no Video ID"]


def test_a_word_count_that_is_not_a_whole_number_is_reported():
    # "²" counts as a digit to str.isdigit but not to int(): it used to stop the whole check.
    counts = ["abc", "-15", "1,5", "15.0", "²", "15 words"]
    got = problems_of(*(doc(A).replace("Words: 15", f"Words: {c}") for c in counts))
    assert got == [[f"its header word count is not a whole number ({c})"] for c in counts]
    assert (problems_of(doc(A).replace("Words: 15", "Words: 015"))) == [[]]


def test_a_url_that_is_not_a_youtube_link_to_the_video_is_reported():
    canonical = "https://www.youtube.com/watch?v=aaaaaaaaaaa"
    wrong = [
        "https://evil.example/watch?v=aaaaaaaaaaa",  # ended in v=<id>: passed before
        "https://www.youtube.com.evil.example/watch?v=aaaaaaaaaaa",
        "https://www.youtube.com@evil.example/watch?v=aaaaaaaaaaa",
        "ftp://www.youtube.com/watch?v=aaaaaaaaaaa",
        "https://www.youtube.com/watch?v=aaaaaaaaaaa&v=bbbbbbbbbbb",
        "https://www.youtube.com/watch?v=aaaaaaaaaa",  # ten characters
        "see v=aaaaaaaaaaa",
    ]
    got = problems_of(*(doc(A).replace(canonical, u) for u in wrong))
    assert got == [[f"its URL is not a YouTube video link ({u[:60]})"] for u in wrong]
    other = problems_of(doc(A).replace(canonical, f"https://youtu.be/{B}"))
    assert other == [[f"its URL is for another video ({B})"]]


def test_youtube_id_takes_the_links_youtube_makes():
    for url in (
        f"https://www.youtube.com/watch?v={A}",
        f"https://youtube.com/watch?v={A}&t=30s",
        f"http://m.youtube.com/watch?list=PL1&v={A}",
        f"https://youtu.be/{A}",
        f"https://www.youtube.com/shorts/{A}",
        f"https://www.youtube.com/embed/{A}",
        f"https://www.youtube.com/live/{A}",
        f"  https://WWW.YOUTUBE.COM/watch?v={A}  ",
    ):
        assert audit.youtube_id(url) == A, url
    for url in (
        "",
        f"https://youtu.be/{A}/extra",
        f"https://www.youtube.com/watch/{A}",
        f"https://www.youtube.com:8443/watch?v={A}",
        f"https://user@www.youtube.com/watch?v={A}",
        f"https://www.youtube.com/channel/{A}",
        "https://[::1/watch?v=x",
    ):
        assert audit.youtube_id(url) is None, url


def test_a_file_missing_from_the_listing_is_looked_up_on_its_own(monkeypatch):
    # In the folder, but the listing (taken a moment before) did not have it.
    d, (f1, f2) = folder(("1.md", doc(A), MD, {}), ("photo.png", "x", "image/png", {}))
    monkeypatch.setattr(audit.drive_mod, "list_docs", lambda *a: [])
    _, problems = check(d, {A: entry(f1), B: entry(f2)})
    assert problems == [(B, "Talk", "not a transcript file (image/png)")]


def test_a_file_whose_download_fails_is_reported_and_the_rest_are_checked(monkeypatch):
    d, (f1, f2) = folder(("1.md", doc(A), MD, {}), ("2.md", doc(C), MD, {}))
    real = audit.drive_mod.read_text

    def read(drive, fid, mime=""):
        if fid == f1:
            raise RuntimeError("connection lost")
        return real(drive, fid, mime)

    monkeypatch.setattr(audit.drive_mod, "read_text", read)
    _, problems = check(d, {A: entry(f1), B: entry(f2)})
    assert (A, "Talk", "could not be read: connection lost") in problems
    assert (B, "Talk", f"its header names another video ({C})") in problems


def test_the_command_reports_the_drive_check_and_changes_nothing(tmp_path, monkeypatch, capsys):
    from yt2drive.pipeline import auth

    d, (f1,) = folder(("1.md", doc(A), MD, {}))
    before = copy.deepcopy(d.store)
    monkeypatch.setattr(auth, "drive_service", lambda: d)
    monkeypatch.setattr(auth, "_profile", None)
    monkeypatch.setattr(audit, "STATE_DIR", tmp_path)
    monkeypatch.setattr(audit, "CONFIG_DIR", tmp_path)
    entries = {
        A: {**entry(f1), "video_id": A},
        B: {**entry("gone"), "video_id": B},
    }
    data = {"folder_id": "F", "entries": entries}
    (tmp_path / "good.json").write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "bad.json").write_text("{cut off", encoding="utf-8")
    argv = ["audit", "--verify", "--account", "work"]
    for name in ("good.json", "bad.json", "absent.json"):
        argv += ["--manifest", name]
    monkeypatch.setattr("sys.argv", argv)
    assert audit.main() == 0
    out, err = capsys.readouterr()
    assert auth.active_profile() == "work"
    assert "### good: 2 transcripts checked, 1 problems" in out
    assert f"- `{B}` Talk — missing from Drive" in out
    assert "### bad" not in out and "### absent" not in out
    assert "checking good.json: 2/2" in err
    assert d.store == before
