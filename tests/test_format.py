"""The transcript header and Markdown front matter."""

from __future__ import annotations

import pytest

from yt2drive.pipeline import format as fmt

TRICKY = 'Debate: Is "X" a #1 Problem? | Part 2'


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("A_B test", "A_B test"),
        ("A：B", "A:B"),
        ("  a   b  ", "a b"),
        ("Episode 5_", "Episode 5_"),
    ],
)
def test_normalize_title(raw, expected):
    assert fmt.normalize_title(raw) == expected


def test_empty_body_still_has_a_header():
    assert "Words: 0" in fmt.build_document("T", "abc12345678", "", "src")


def test_markdown_round_trips():
    md = fmt.build_markdown(TRICKY, "-a_b1234567", "one  two\nthree", fmt.SOURCE_CAPTIONS)
    assert md.startswith("---\nTitle: ")
    assert f"\n# {TRICKY}\n" in md
    hdr = fmt.parse_header(md)
    assert hdr["Title"] == TRICKY
    assert hdr["Video ID"] == "-a_b1234567"
    assert hdr["Words"] == "3"
    assert fmt.split_document(md)[1] == "one two three"


def test_front_matter_is_valid_yaml():
    yaml = pytest.importorskip("yaml")
    md = fmt.build_markdown(TRICKY, "-a_b1234567", "body", fmt.SOURCE_CAPTIONS)
    fm = yaml.safe_load(md.split("---\n")[1])
    assert fm["Title"] == TRICKY
    assert fm["Video ID"] == "-a_b1234567"


def test_text_document_converts_to_markdown_without_loss():
    txt = fmt.build_document(TRICKY, "abc12345678", "alpha beta: gamma", fmt.SOURCE_CAPTIONS)
    fields, body = fmt.split_document(txt)
    assert body == "alpha beta: gamma"
    assert fields["Video ID"] == "abc12345678"
    assert fields["Title"] == TRICKY
    conv = fmt.build_markdown(fields["Title"], fields["Video ID"], body, fields["Source"])
    assert fmt.parse_header(conv)["Words"] == fields["Words"]


def test_unrecognised_text_is_not_a_transcript():
    assert fmt.split_document("just some words") == ({}, "")


@pytest.mark.parametrize("build", [fmt.build_document, fmt.build_markdown])
def test_retitle_matches_a_document_built_with_the_new_title(build):
    old = build("Interview", "abc12345678", "Title: Interview, he said.", fmt.SOURCE_CAPTIONS)
    new = fmt.retitle(old, TRICKY)
    assert new == build(TRICKY, "abc12345678", "Title: Interview, he said.", fmt.SOURCE_CAPTIONS)
    assert fmt.parse_header(new)["Title"] == TRICKY
    assert fmt.split_document(new)[1] == "Title: Interview, he said."


def test_retitle_keeps_fields_added_by_hand():
    old = fmt.build_document("Old", "abc12345678", "body", "src").replace(
        "Source:", "Notes: mine\nSource:"
    )
    new = fmt.retitle(old, "New")
    assert new == old.replace("Title: Old", "Title: New")


def test_retitle_needs_a_header():
    assert fmt.retitle("just some words", "New") is None
    no_title = fmt.build_document("Old", "abc12345678", "body", "src").replace("Title: Old\n", "")
    assert fmt.retitle(no_title, "New") is None


@pytest.mark.parametrize("title", ['"Quoted"', '"Two" and "three"', '""', '"', "Plain"])
def test_text_header_titles_round_trip(title):
    doc = fmt.build_document(title, "abc12345678", "body", fmt.SOURCE_CAPTIONS)
    assert fmt.parse_header(doc)["Title"] == title
    md = fmt.build_markdown(title, "abc12345678", "body", fmt.SOURCE_CAPTIONS)
    assert fmt.parse_header(md)["Title"] == title


CUT_SHORT = {
    "front matter never closed": "---\nTitle: T\nVideo ID: abc12345678\nHello.",
    "front matter without a title": "---\nVideo ID: abc12345678\n---\nHello.",
    "text header without a title": f"Video ID: abc12345678\n{fmt.DELIMITER}\nHello.",
}


@pytest.mark.parametrize("text", CUT_SHORT.values(), ids=CUT_SHORT)
def test_a_damaged_header_is_never_rewritten(text):
    # None: the caller renames the file and leaves its content alone.
    assert fmt.retitle(text, "New") is None


def test_a_quoted_title_damaged_by_hand_is_read_as_it_stands():
    md = '---\nTitle: "a \\q b"\nVideo ID: "abc12345678"\n---\n\nHello.\n'
    fields, body = fmt.split_document(md)
    assert (fields["Title"], fields["Video ID"], body) == ('"a \\q b"', "abc12345678", "Hello.")
