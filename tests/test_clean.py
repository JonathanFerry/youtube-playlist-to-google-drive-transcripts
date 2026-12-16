"""Caption cleaning: remove rolling repetition, keep speech."""

from __future__ import annotations

import unittest
from pathlib import Path

from yt2drive.pipeline import clean


class Cleaner(unittest.TestCase):
    """Remove rolling repetition, keep speech."""

    def text(self, vtt):
        from yt2drive.pipeline import clean

        return clean.vtt_to_text(vtt)[0]

    def test_rolling_fixture(self):
        vtt = (Path(__file__).parent / "data" / "rolling_auto.vtt").read_text(encoding="utf-8")
        self.assertEqual(
            self.text(vtt),
            (
                "so today we're going to talk about how the archive keeps track of videos "
                "and why a title is not enough two interviews can share a title no really two "
                "of them the number we saw was 42 and then we took the train to Rome was late "
                "I said it again I said it again thank you thank you all"
            ),
        )

    def test_manual_captions(self):
        vtt = (
            "WEBVTT\n\nSTYLE\n::cue { color: white }\n\nNOTE written by hand\n\n"
            "1\n00:01.000 --> 00:03.000\n- [Anna] Who's there?\n<i>It's me.</i>\n\n"
            "2\n00:04.000 --> 00:06.000 line:90%\n[applause] Caf\u00e9 &amp; \u201cquotes\u201d\n\n"
            "3\n00:07.000 --> 00:08.000\n7\n\n"
            "intro-cue\n00:20.000 --> 00:21.000\nWho's there?\n"
        )
        self.assertEqual(
            self.text(vtt), "Who's there? It's me. Caf\u00e9 & \u201cquotes\u201d 7 Who's there?"
        )

    def test_repetition_later_in_time_is_kept(self):
        vtt = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nI<00:00:00.500><c> agree.</c>\n\n"
            "00:00:09.000 --> 00:00:10.000\nI agree.\n"
        )
        self.assertEqual(self.text(vtt), "I agree. I agree.")

    def test_one_word_overlap_is_not_merged(self):
        vtt = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nwhat<00:00:00.500><c> I</c> said was that\n\n"
            "00:00:02.000 --> 00:00:04.000\nthat is wrong\n"
        )
        self.assertEqual(self.text(vtt), "what I said was that that is wrong")

    def test_manual_captions_keep_every_cue(self):
        vtt = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nSo is the answer yes or no?\n\n"
            "00:00:02.000 --> 00:00:03.000\nNo.\n\n"
            "00:00:03.000 --> 00:00:05.000\nI said the answer is yes.\n\n"
            "00:00:05.000 --> 00:00:06.000\nThe answer is yes.\n"
        )
        self.assertEqual(
            self.text(vtt),
            "So is the answer yes or no? No. I said the answer is yes. The answer is yes.",
        )

    def test_rolling_captions_are_still_deduplicated(self):
        vtt = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n \nwe<00:00:01.000><c> took</c>\n\n"
            "00:00:02.000 --> 00:00:04.000\nwe took\nthe<00:00:03.000><c> train</c>\n"
        )
        self.assertEqual(self.text(vtt), "we took the train")

    def test_windows_line_endings_and_no_header(self):
        vtt = "00:00:00.000 --> 00:00:01.000\r\nHello.\r\n\r\n00:00:05.000 --> 00:00:06.000\r\nBye.\r\n"
        self.assertEqual(self.text(vtt), "Hello. Bye.")


class CleanerSpeech(unittest.TestCase):
    """Short and repeated answers are speech."""

    def test_short_word_is_spoken(self):
        cues = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nNobody left.\n\n"
            "00:00:06.000 --> 00:00:07.000\nNo\n"
        )
        self.assertEqual(clean.vtt_to_text(cues)[0], "Nobody left. No")

    def test_numeric_answer_is_spoken(self):
        cues = (
            "WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.000\nHow many?\n\n"
            "2\n00:00:03.000 --> 00:00:04.000\n42\n"
        )
        self.assertEqual(clean.vtt_to_text(cues)[0], "How many? 42")

    def test_overlap_in_a_rolling_cue(self):
        cues = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\nWe<00:00:01.000><c> took</c> the train\n\n"
            "00:00:02.000 --> 00:00:05.000\nthe train to Rome.\n"
        )
        self.assertEqual(clean.vtt_to_text(cues)[0], "We took the train to Rome.")


def test_empty_input():
    body, stats = clean.vtt_to_text("")
    assert body == ""
    assert stats["words"] == 0


def test_header_only_input():
    assert clean.vtt_to_text("WEBVTT\nKind: captions\nLanguage: en\n")[0] == ""


def test_speaker_labels_go_but_bracketed_speech_stays():
    from yt2drive.pipeline.clean import _clean_line

    cases = {
        "[JOHN] Hello there.": "Hello there.",
        "- [Man]: Over here.": "Over here.",
        "[Speaker 2] Yes.": "Yes.",
        "[Dr. Jane Smith] Thanks.": "Thanks.",
        "[2019] was the year it changed.": "[2019] was the year it changed.",
        "[sic] they said so.": "[sic] they said so.",
        "Mid-line [JOHN] stays.": "Mid-line [JOHN] stays.",
    }
    for raw, want in cases.items():
        assert _clean_line(raw) == want, raw
