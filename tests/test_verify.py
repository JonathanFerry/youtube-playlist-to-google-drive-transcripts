"""yt2drive audit --verify: each transcript in Drive checked against its manifest entry, reading only."""

from __future__ import annotations

import copy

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
