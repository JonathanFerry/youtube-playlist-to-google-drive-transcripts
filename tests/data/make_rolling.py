"""Write YouTube-style rolling auto-caption fixtures (synthetic text).

YouTube's automatic captions show two lines: the previous line, plain,
and the line being spoken, with a timing tag before each word. Each line
gets a ~10 ms cue that shows it alone once it is complete. This script
reproduces that layout from plain sentences, so the cleaner can be
checked against the real format without any real transcript.

    python tests/data/make_rolling.py   # rewrites tests/data/rolling_*.vtt
"""

from pathlib import Path

HERE = Path(__file__).resolve().parent


def ts(t):
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


def rolling(lines, words_per_sec=2.5):
    out = ["WEBVTT", "Kind: captions", "Language: en", ""]
    t, prev = 0.0, ""
    for line in lines:
        words = line.split()
        dur = len(words) / words_per_sec
        tagged, wt = words[0], t
        for w in words[1:]:
            wt += 1 / words_per_sec
            tagged += f"<{ts(wt)}><c> {w}</c>"
        out += [
            f"{ts(t)} --> {ts(t + dur)} align:start position:0%",
            prev if prev else " ",
            tagged,
            "",
        ]
        out += [f"{ts(t + dur)} --> {ts(t + dur + 0.01)} align:start position:0%", line, " ", ""]
        t, prev = t + dur + 0.01, line
    return "\n".join(out) + "\n"


SPEECH = [
    "so today we're going to talk about",
    "how the archive keeps track of videos",
    "and why a title is not enough",
    "two interviews can share a title",
    "no",
    "really two of them",
    "the number we saw was 42",
    "42",
    "and then we took the train",
    "the train to Rome was late",
    "I said it again I said it again",
    "[Music]",
    "thank you thank you all",
]

if __name__ == "__main__":
    (HERE / "rolling_auto.vtt").write_text(rolling(SPEECH), encoding="utf-8")
    print("wrote rolling_auto.vtt")
