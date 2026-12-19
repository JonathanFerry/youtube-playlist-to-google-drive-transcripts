"""Caption cleaning: remove rolling repetition, keep speech."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

import pytest

from yt2drive.pipeline import clean

DATA = Path(__file__).parent / "data"


def _make_rolling():
    spec = importlib.util.spec_from_file_location("make_rolling", DATA / "make_rolling.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


make_rolling = _make_rolling()


class Cleaner(unittest.TestCase):
    """Remove rolling repetition, keep speech."""

    def text(self, vtt):
        from yt2drive.pipeline import clean

        return clean.vtt_to_text(vtt)[0]

    def test_rolling_fixture(self):
        vtt = (DATA / "rolling_auto.vtt").read_text(encoding="utf-8")
        spoken = " ".join(line for line in make_rolling.SPEECH if line != "[Music]")
        self.assertEqual(self.text(vtt), spoken)
        self.assertIn("was 42 42 and then we took the train the train to Rome", spoken)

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

    def test_rolling_cue_adds_only_its_new_line(self):
        # The second line of a rolling cue is new speech even when it
        # starts with the words the first line ended on.
        cues = (
            "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n \nWe<00:00:01.000><c> took</c> the train\n\n"
            "00:00:02.000 --> 00:00:02.010\nWe took the train\n \n\n"
            "00:00:02.010 --> 00:00:04.000\nWe took the train\nthe<00:00:03.000><c> train</c> to Rome.\n"
        )
        self.assertEqual(clean.vtt_to_text(cues)[0], "We took the train the train to Rome.")


# Speech a person really repeats, in YouTube's rolling layout. Each line
# is one rolling cue, built by tests/data/make_rolling.py.
REPEATED_SPEECH = {
    "one-word answer found mid-line": ["no one expected that did they", "no", "not at all"],
    "short line found mid-line": ["the train to Rome was late again", "Rome", "yes Rome"],
    "answer contained in the question": ["so do you think the answer is no", "no", "okay thanks"],
    "reply echoing the previous line": ["did you say it was in Paris", "in Paris", "right"],
    "answer repeating part of the question": [
        "we can go now or we can wait",
        "we can wait",
        "fine",
    ],
    "word said twice": ["is it true", "no", "no", "it is not"],
    "phrase said twice in one line": ["we met in Paris in Paris", "in the spring"],
    "phrase said again on the next line": ["we met in Paris", "in Paris", "in the spring"],
}


@pytest.mark.parametrize("lines", REPEATED_SPEECH.values(), ids=REPEATED_SPEECH.keys())
def test_repeated_speech_is_kept(lines):
    vtt = make_rolling.rolling(lines)
    body, stats = clean.vtt_to_text(vtt)
    assert body == " ".join(lines)
    assert stats["kept_lines"] == len(lines)


def test_music_line_adds_nothing():
    vtt = make_rolling.rolling(["thanks for watching", "[Music]", "see you next time"])
    assert clean.vtt_to_text(vtt)[0] == "thanks for watching see you next time"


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


def test_space_goes_before_punctuation_but_not_before_a_leading_dot():
    vtt = (
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nfrom Java to .NET , really ?\n"
        "\n00:00:03.000 --> 00:00:05.000\nthe .env file , a .22\n"
        "\n00:00:05.000 --> 00:00:07.000\n, yes . wait ...\n"
    )
    want = "from Java to .NET, really? the .env file, a .22, yes. wait..."
    assert clean.vtt_to_text(vtt)[0] == want


def test_formatting_typed_as_text_is_removed():
    from yt2drive.pipeline.clean import vtt_to_text

    vtt = (
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n"
        '&lt;i&gt;Still here&lt;/i&gt; &lt;font color="#fff"&gt;now&lt;/font&gt;\n'
        "\n00:00:03.000 --> 00:00:05.000\nif a &lt; b and c &gt; d\n"
    )
    assert vtt_to_text(vtt)[0] == "Still here now if a < b and c > d"


def _vtt(cues):
    return "WEBVTT\n\n" + "\n\n".join(
        f"00:{n // 60:02}:{n % 60:02}.000 --> 00:{n // 60:02}:{n % 60:02}.900\n" + "\n".join(lines)
        for n, lines in cues
    )


SPEECH = [
    "The river rose again last night,",
    "and the old bridge was closed",
    "The river was closed, no no no,",
    "until the water fell.",
]


def test_captions_that_grow_word_by_word_are_kept_once():
    shown, cues = [], []
    for line in SPEECH:
        words = line.split()
        for k in range(1, len(words) + 1):
            cues.append([*shown, " ".join(words[:k])])
        shown = [*shown, line][-2:]
        cues.append(shown)  # the top line scrolls away, nothing is added
    assert clean.vtt_to_text(_vtt(enumerate(cues)))[0] == " ".join(SPEECH)


def test_captions_that_scroll_by_whole_lines_are_kept_once():
    lines = [f"line {n} of what was said" for n in range(12)]
    cues = [lines[max(n - 2, 0) : n + 1] for n in range(12)]
    assert clean.vtt_to_text(_vtt(enumerate(cues)))[0] == " ".join(lines)


def test_a_few_captions_that_open_with_the_last_one_are_speech():
    cues = [[f"Question {n}?"] for n in range(12)]
    cues[4:6] = [["No."], ["No.", "Never."]]
    want = " ".join(line for cue in cues for line in cue)
    assert clean.vtt_to_text(_vtt(enumerate(cues)))[0] == want


def test_a_cue_given_several_times_at_one_time_is_kept_once():
    cues = [(0, ["It is true."]), (0, ["It is true."]), (0, ["So it is."]), (5, ["It is true."])]
    assert clean.vtt_to_text(_vtt(cues))[0] == "It is true. So it is. It is true."
