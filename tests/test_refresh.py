"""yt2drive refresh: transcripts made again in place, and the ones it must leave."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from tests.support import FID, PLAYLIST, A, B, Base, C, txt
from yt2drive import sync
from yt2drive.pipeline import clean, config, fetch, resilience
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import manifest as mf
from yt2drive.tools import refresh

MD = "text/markdown"


def vtt(*lines):
    cues = (
        f"00:00:{i:02d}.000 --> 00:00:{i + 1:02d}.000\n{line}\n" for i, line in enumerate(lines)
    )
    return "WEBVTT\n\n" + "\n".join(cues)


class Refresh(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(refresh, "drive_service", return_value=self.drive))
        self.enterContext(patch.object(refresh, "STATE_DIR", self.root))
        self.enterContext(patch("yt2drive.tools.convert_to_markdown.CONFIG_DIR", self.root))
        self.enterContext(patch.object(fetch, "ytdlp_path", return_value="yt-dlp"))
        self.cfg = config.Config(PLAYLIST, "", "F", "md", "home", False, True, 20)
        self.enterContext(patch.object(config, "load", return_value=self.cfg))
        self.captions = {}
        self.fetched = []
        self.enterContext(patch.object(fetch, "captions", self.fetch))

    def fetch(self, vid, cookies=""):
        self.fetched.append(vid)
        answer = self.captions[vid]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def add(self, vid, body, builder=fmt.build_markdown, mime=MD, text=None, title="Talk: one"):
        name = fmt.normalize_title(title) + (".md" if mime == MD else ".txt")
        return self.drive.add(name, text or txt(title, vid, body, builder), mime)

    def track(self, *rows, name="manifest.json"):
        self.manifest(rows, name=name)

    def entries(self, name="manifest.json"):
        return json.loads((self.root / name).read_text())["entries"]

    def test_a_changed_transcript_is_rewritten_in_the_same_file(self):
        fid = self.add(A, "we said no to it")
        before = dict(self.drive.store[fid])
        self.track((A, fid))
        self.captions[A] = vtt("we said no,", "no to it")
        self.assertEqual(self.cli(refresh, "--apply"), 0)
        after = self.drive.store[fid]
        self.assertEqual(
            after["content"], txt("Talk: one", A, "we said no, no to it", fmt.build_markdown)
        )
        self.assertEqual((after["name"], after["mimeType"]), (before["name"], MD))
        self.assertEqual((len(self.drive.store), self.drive.trashed), (1, []))
        entry = self.entries()[A]
        self.assertEqual((entry["text_rules"], entry["word_count"]), (clean.TEXT_RULES, 6))
        # The old text is kept beside the manifest, readable by this user only.
        saved = self.root / "refresh-backup" / "manifest" / f"{A}.md"
        self.assertEqual(saved.read_text(encoding="utf-8"), before["content"])
        # Nothing is left to do, so a second run downloads nothing.
        self.fetched.clear()
        self.assertEqual(self.cli(refresh, "--apply"), 0)
        self.assertEqual(self.fetched, [])

    def test_a_text_file_stays_a_text_file(self):
        fid = self.add(A, "one two three", fmt.build_document, "text/plain")
        self.track((A, fid))
        self.captions[A] = vtt("one two three four")
        self.assertEqual(self.cli(refresh, "--apply"), 0)
        f = self.drive.store[fid]
        self.assertEqual(
            (f["content"], f["mimeType"]), (txt("Talk: one", A, "one two three four"), "text/plain")
        )

    def test_an_unchanged_transcript_is_marked_and_not_written(self):
        fid = self.add(A, "one two three")
        self.track((A, fid))
        stamp = self.drive.store[fid]["modifiedTime"]
        self.captions[A] = vtt("one two three")
        self.assertEqual(self.cli(refresh, "--apply"), 0)
        self.assertEqual(self.drive.store[fid]["modifiedTime"], stamp)
        self.assertEqual(self.entries()[A]["text_rules"], clean.TEXT_RULES)
        self.assertFalse((self.root / "refresh-backup").exists())

    def test_a_dry_run_changes_nothing_and_fetches_only_when_asked(self):
        fid = self.add(A, "one two")
        self.track((A, fid))
        files, saved = dict(self.drive.store[fid]), self.entries()
        self.captions[A] = vtt("one two three")
        self.assertEqual(self.cli(refresh), 0)
        self.assertEqual(self.fetched, [])
        self.assertIn("manifest: 1 to refresh", self.out.getvalue())
        self.assertEqual(self.cli(refresh, "--fetch"), 0)
        self.assertEqual(self.fetched, [A])
        self.assertIn("2 -> 3 words", self.out.getvalue())
        self.assertEqual((self.drive.store[fid], self.entries()), (files, saved))

    def test_what_a_person_may_have_changed_is_left_and_listed(self):
        good = txt("Talk: one", A, "one two three", fmt.build_markdown)
        cases = {
            "a paragraph added": good + "\nMy note.\n",
            "a header field added": good.replace("Words:", "Tags: mine\nWords:"),
            "a title changed": good.replace("# Talk: one", "# My title"),
            "a word added to the text": good.replace("two", "two and"),
            "no header": "one two three",
            "another video's header": good.replace(A, B),
            "made by bootstrap": good.replace(fmt.SOURCE_CAPTIONS, "other"),
        }
        self.captions[A] = vtt("one two three four")
        for label, text in cases.items():
            with self.subTest(label):
                self.drive.store.clear()
                self.fetched.clear()
                fid = self.add(A, "", text=text)
                self.track((A, fid))
                self.assertEqual(self.cli(refresh, "--apply"), 4)
                self.assertEqual(self.drive.store[fid]["content"], text)
                self.assertEqual(self.fetched, [])
                self.assertEqual(self.entries()[A]["text_rules"], 0)
                self.assertIn("not refreshed", self.entries()[A]["note"])

    def test_trashed_files_and_google_docs_are_left(self):
        doc = self.add(A, "one", mime="application/vnd.google-apps.document")
        gone = self.add(B, "one")
        self.drive.store[gone]["trashed"] = True
        self.track((A, doc), (B, gone))
        self.assertEqual(self.cli(refresh, "--apply"), 4)
        self.assertIn("Google Docs are not refreshed", self.out.getvalue())
        self.assertIn("in the Trash", self.out.getvalue())
        self.assertEqual(self.fetched, [])

    def test_a_much_shorter_or_empty_text_is_not_written(self):
        old = " ".join(f"w{n}" for n in range(10))
        for new, written in ((7, False), (0, False), (8, True)):
            with self.subTest(words=new):
                fid = self.add(A, old)
                before = self.drive.store[fid]["content"]
                self.track((A, fid))
                self.captions[A] = vtt(" ".join(f"w{n}" for n in range(10 - new, 10)))
                self.assertEqual(self.cli(refresh, "--apply"), 0 if written else 4)
                self.assertEqual(self.drive.store[fid]["content"] != before, written)

    def test_captions_in_capitals_do_not_replace_ordinary_ones(self):
        fid = self.add(A, "one two three")
        self.track((A, fid))
        self.captions[A] = vtt("ONE TWO THREE FOUR")
        self.assertEqual(self.cli(refresh, "--apply"), 4)
        self.assertIn("all in capitals", self.out.getvalue())
        self.assertIn("one two three", self.drive.store[fid]["content"])
        # Text that was in capitals already can still be brought up to date.
        self.assertEqual(refresh.looks_worse("ONE TWO THREE", "ONE TWO THREE FOUR"), "")

    def test_a_long_passage_broken_up_by_everyday_phrases_counts_as_lost(self):
        kept = " ".join(f"w{n}" for n in range(3000)) + " you know what I mean"
        end = " ".join(
            f"x{n}" + (" you know what I mean" if n % 37 == 36 else "") for n in range(300)
        )
        self.assertIn("lacks the passage", refresh.looks_worse(f"{kept} {end}", kept))
        self.assertEqual(refresh.looks_worse(kept, f"{kept} {end}"), "")

    def test_captions_stuck_on_a_phrase_do_not_replace_good_ones(self):
        phrase = "and then we send one more message "
        old = "this is what we said at first " + phrase * 2 + "and that was it"
        stuck = old.replace(phrase * 2, phrase * 9)
        self.assertIn("over and over", refresh.looks_worse(old, stuck))
        self.assertEqual(refresh.looks_worse(stuck, stuck + "so"), "")
        # A chant or a chorus of few words is speech.
        self.assertEqual(refresh.looks_worse(old, old + " let them through" * 8), "")

    def test_a_text_that_has_its_lines_twice_may_get_shorter(self):
        lines = [" ".join(f"w{n}x{k}" for k in range(9)) for n in range(40)]
        new = " ".join(lines)
        old = " ".join(f"{line} {line} {line}" for line in lines)
        self.assertEqual(refresh.looks_worse(old, new), "")
        self.assertIn("lacks the passage", refresh.looks_worse(old, " ".join(lines[:20])))
        self.assertIn("much shorter", refresh.looks_worse(new, " ".join(lines[:20])))

    def test_unpunctuated_captions_do_not_replace_punctuated_ones(self):
        fid = self.add(A, "We said: no, to it. And then, we left.")
        self.track((A, fid))
        self.captions[A] = vtt("we said no to it and then we left")
        self.assertEqual(self.cli(refresh, "--apply"), 4)
        self.assertIn("lost the punctuation", self.out.getvalue())
        self.assertIn("We said: no,", self.drive.store[fid]["content"])

    def test_a_transcript_in_capitals_gives_way_to_ordinary_captions(self):
        # Live television captions have punctuation; the automatic ones that replace them may not.
        fid = self.add(A, "WE SAID: NO, TO IT. THEN, WE LEFT.")
        self.track((A, fid))
        self.captions[A] = vtt("we said no to it and then we left")
        self.assertEqual(self.cli(refresh, "--apply"), 0)
        self.assertIn("we said no to it", self.drive.store[fid]["content"])

    def test_captions_of_part_of_a_video_give_way_to_those_of_all_of_it(self):
        start = "Hello, and welcome. Tonight, we debate."
        whole = "hello and welcome tonight we debate " + " ".join(f"w{n}" for n in range(60))
        self.assertEqual(refresh.looks_worse(start, whole), "")
        self.assertIn("lost the punctuation", refresh.looks_worse(start, whole[:35]))

    def test_an_edit_made_during_the_download_is_kept(self):
        fid = self.add(A, "one two three")
        self.track((A, fid))

        def slow(vid, cookies=""):
            self.drive.store[fid]["content"] += "\nMy note.\n"
            return vtt("one two three four")

        with patch.object(fetch, "captions", side_effect=slow):
            self.assertEqual(self.cli(refresh, "--apply"), 4)
        self.assertIn("My note.", self.drive.store[fid]["content"])
        self.assertIn("while its captions", self.entries()[A]["note"])

    def test_files_deleted_from_drive_are_listed_and_do_not_stop_the_run(self):
        rows = [(f"v{n:010d}", f"missing{n}") for n in range(6)]
        fid = self.add(A, "one two")
        self.track(*rows, (A, fid))
        self.captions[A] = vtt("one two three")
        self.assertEqual(self.cli(refresh, "--apply"), 4)
        self.assertIn("no longer in Drive", self.out.getvalue())
        self.assertEqual(self.entries()[A]["text_rules"], clean.TEXT_RULES)

    def test_a_lost_passage_keeps_the_old_text(self):
        old = [f"w{n}" for n in range(1000)]
        n = refresh.PASSAGE
        lost = refresh.lost_passage
        self.assertEqual(
            lost(" ".join(old), " ".join(old[: -n - 2])), "w956 w957 w958 w959 w960 w961 w962 w963"
        )
        self.assertIn("w498", lost(" ".join(old), " ".join(old[:500] + old[500 + n :])))
        self.assertEqual(lost(" ".join(old), " ".join(old[: -n // 2])), "")
        # One word in four heard differently is another track, not a loss.
        other = [w if i % 4 else "x" for i, w in enumerate(old)]
        self.assertEqual(lost(" ".join(old), " ".join(other)), "")
        self.assertEqual(lost("It\u2019s THE end", "its the end"), "")

    def test_an_incomplete_download_is_tried_once_more(self):
        old = " ".join(f"w{n}" for n in range(1000))
        fid = self.add(A, old)
        self.track((A, fid))
        part, whole = vtt(old[:4000]), vtt(old + " end")
        answers = [part, whole]
        with patch.object(fetch, "captions", lambda *_: answers.pop(0)):
            self.assertEqual(self.cli(refresh, "--apply"), 0)
        self.assertTrue(self.drive.store[fid]["content"].endswith("w999 end\n"))
        self.track((A, fid))
        before = self.drive.store[fid]["content"]
        answers = [part, part, whole]
        with patch.object(fetch, "captions", lambda *_: answers.pop(0)):
            self.assertEqual(self.cli(refresh, "--apply"), 4)
        self.assertEqual((len(answers), self.drive.store[fid]["content"]), (1, before))

    def test_a_video_that_is_gone_keeps_its_transcript_and_goes_last(self):
        a, b = self.add(A, "one two"), self.add(B, "one two")
        self.track((A, a), (B, b))
        self.captions = {A: fetch.Unavailable("private video"), B: vtt("one two three")}
        self.assertEqual(self.cli(refresh, "--apply", "--limit", "1"), 0)
        self.assertEqual(self.entries()[A]["status"], mf.COMPLETED)
        self.assertIn("private video", self.entries()[A]["note"])
        self.assertIn("one two", self.drive.store[a]["content"])
        self.assertEqual(self.cli(refresh, "--apply", "--limit", "1"), 0)
        self.assertEqual(self.fetched, [A, B])
        self.assertIn("one two three", self.drive.store[b]["content"])

    def test_throttling_stops_the_run_and_the_next_one_carries_on(self):
        ids = {v: self.add(v, "one two") for v in (A, B, C)}
        self.track(*ids.items())
        self.captions = {
            A: vtt("one two three"),
            B: fetch.RateLimited("429"),
            C: fetch.RateLimited("429"),
        }
        self.assertEqual(self.cli(refresh, "--apply"), 2)
        self.assertEqual(
            [self.entries()[v]["text_rules"] for v in (A, B, C)], [clean.TEXT_RULES, 0, 0]
        )
        self.fetched.clear()
        self.captions[B] = self.captions[C] = vtt("one two three")
        self.assertEqual(self.cli(refresh, "--apply"), 0)
        self.assertEqual(self.fetched, [C, B])

    def test_one_video_youtube_keeps_refusing_does_not_hold_up_the_rest(self):
        ids = {v: self.add(v, "one two") for v in (A, B, C)}
        self.track(*ids.items())
        self.captions = dict.fromkeys(ids, vtt("one two three"))
        self.captions[A] = fetch.RateLimited("429")
        self.assertEqual(self.cli(refresh, "--apply"), 4)
        self.assertEqual(
            [self.entries()[v]["text_rules"] for v in (A, B, C)],
            [0, clean.TEXT_RULES, clean.TEXT_RULES],
        )
        self.assertIn("refused its captions", self.entries()[A]["note"])

    def test_refused_videos_with_a_served_one_between_do_not_stop_the_run(self):
        ids = {v: self.add(v, "one two") for v in (A, B, C)}
        self.track(*ids.items())
        self.captions = dict.fromkeys(ids, fetch.RateLimited("429"))
        self.captions[B] = vtt("one two three")
        self.assertEqual(self.cli(refresh, "--apply"), 4)
        self.assertEqual(list(dict.fromkeys(self.fetched)), [A, B, C])
        self.assertEqual(self.entries()[B]["text_rules"], clean.TEXT_RULES)

    def test_failures_in_a_row_stop_the_run(self):
        rows = [(f"v{n:010d}", self.add(f"v{n:010d}", "one two")) for n in range(8)]
        self.track(*rows)
        self.captions = {v: fetch.FetchFailed("connection reset") for v, _ in rows}
        self.assertEqual(self.cli(refresh, "--apply"), 2)
        self.assertEqual(len(self.fetched), 5)

    def test_one_failure_is_listed_and_tried_again(self):
        ids = {v: self.add(v, "one two") for v in (A, B)}
        self.track(*ids.items())
        self.captions = {A: fetch.FetchFailed("odd answer"), B: vtt("one two three")}
        self.assertEqual(self.cli(refresh, "--apply"), 4)
        self.captions[A] = vtt("one two three")
        self.assertEqual(self.cli(refresh, "--apply"), 0)
        self.assertEqual(self.entries()[A]["note"], "")

    def test_a_full_drive_stops_at_the_first_write(self):
        ids = {v: self.add(v, "one two") for v in (A, B)}
        self.track(*ids.items())
        self.captions = dict.fromkeys(ids, vtt("one two three"))
        full = resilience.QuotaExhausted(resilience.STORAGE_FULL)
        with patch.object(refresh, "replace_content", side_effect=full) as write:
            self.assertEqual(self.cli(refresh, "--apply"), 2)
        self.assertEqual(write.call_count, 1)
        self.assertIn("storage is full", self.out.getvalue())

    def test_a_write_whose_record_was_lost_is_found_done(self):
        fid = self.add(A, "one two")
        self.track((A, fid))
        self.captions[A] = vtt("one two three")
        with patch.object(mf.Manifest, "save", side_effect=mf.ManifestSaveError("disk full")):
            self.assertEqual(self.cli(refresh, "--apply"), 5)
        with patch.object(refresh, "replace_content") as write:
            self.assertEqual(self.cli(refresh, "--apply"), 0)
        write.assert_not_called()

    def test_each_old_text_is_saved_and_none_is_replaced(self):
        entry = mf.Entry(A, mf.COMPLETED)
        paths = [refresh.back_up("Job", entry, t, True) for t in ("one", "two", "one")]
        self.assertEqual([p.name for p in paths], [f"{A}.md", f"{A}.2.md", f"{A}.md"])
        self.assertEqual([p.read_text() for p in paths], ["one", "two", "one"])

    def test_requests_are_paced_and_slow_down_when_throttled(self):
        ids = {v: self.add(v, "one two") for v in (A, B, C)}
        self.track(*ids.items())
        self.captions = dict.fromkeys(ids, vtt("one two"))
        answers = [fetch.RateLimited("429")]

        def flaky(vid, cookies=""):
            if vid == B and answers:
                raise answers.pop()
            return self.captions[vid]

        with (
            patch.object(fetch, "captions", flaky),
            patch.object(refresh.time, "monotonic", return_value=0.0),
            patch.object(refresh.time, "sleep") as sleep,
        ):
            self.assertEqual(self.cli(refresh, "--apply"), 0)
        waits = [c.args[0] for c in sleep.call_args_list]
        self.assertEqual((waits[0], waits[-1]), (3.0, 4.5))  # 20 a minute, then 1.5 times slower

    def test_jobs_accounts_and_locks_are_checked_first(self):
        (self.root / "jobs.toml").write_text(
            f'[[job]]\nname = "One"\nfolder_id = "{FID}"\nplaylist_url = "{PLAYLIST}"\n'
            f'[[job]]\nname = "Two"\nfolder_id = "{FID}2"\nplaylist_url = "{PLAYLIST}2"\n',
            encoding="utf-8",
        )
        fid = self.add(A, "one two")
        self.manifest([(A, fid)], folder=FID, name="one.json")
        self.captions[A] = vtt("one two three")
        self.assertEqual(self.cli(refresh, "--job", "nine"), 1)
        self.assertEqual(self.cli(refresh), 4)  # Two has no manifest
        self.assertIn("two.json is missing", self.out.getvalue())
        with refresh.FolderLock(FID, "one.json"):
            self.assertEqual(self.cli(refresh, "--apply", "--job", "one"), 3)
        with patch.object(fetch, "ytdlp_path", return_value=None):
            self.assertEqual(self.cli(refresh, "--apply", "--job", "one"), 1)
        with patch.object(refresh.auth, "refuse_wrong_account", return_value="wrong account"):
            self.assertEqual(self.cli(refresh, "--apply", "--job", "one"), 1)
        self.assertEqual(self.fetched, [])
        self.assertEqual(self.cli(refresh, "--apply", "--job", "one"), 0)
        text = (self.root / "jobs.toml").read_text()
        (self.root / "jobs.toml").write_text(text + 'account = "other"\n')
        self.assertEqual(self.cli(refresh), 1)

    # refresh --short: transcripts recorded as finished, with the current rules, from part
    # of their captions (before 1.4.5).

    def finished(self, *rows, name="manifest.json"):
        """(video, file, words) entries that a plain refresh takes for up to date."""
        m = mf.Manifest(self.root / name, "F")
        for vid, fid, words, *source in rows:
            entry = mf.Entry(vid, mf.COMPLETED, "Talk", fid, *(source or ["captions"]), words)
            entry.text_rules = clean.TEXT_RULES
            m.record(entry)
        m.save()

    def lengths(self, **seconds):
        self.enterContext(patch.object(fetch, "durations", lambda *_: seconds))

    def test_a_transcript_of_part_of_the_captions_is_found_and_completed(self):
        whole = " ".join(f"w{n}" for n in range(1500))
        half = " ".join(whole.split()[:700])
        a, b = self.add(A, half), self.add(B, whole, title="Talk: two")
        self.finished((A, a, 700), (B, b, 1500))
        self.lengths(**{A: 600, B: 600})  # 70 and 150 words a minute
        self.captions = {A: vtt(whole)}
        self.assertEqual(self.cli(refresh, "--apply"), 0)
        self.assertEqual(self.cli(refresh, "--short"), 0)
        self.assertEqual(self.fetched, [])  # a plain refresh, and a count, download nothing
        self.assertIn("1 under 120 words a minute (0 not judged", self.out.getvalue())
        self.assertEqual(self.cli(refresh, "--short", "--fetch"), 0)
        self.assertIn(half + "\n", self.drive.store[a]["content"])
        self.assertEqual(self.cli(refresh, "--short", "--apply"), 0)
        self.assertEqual(self.fetched, [A, A])  # never the whole one
        self.assertIn("w1499", self.drive.store[a]["content"])
        self.assertEqual(self.entries()[A]["word_count"], 1500)
        saved = list((self.root / refresh.BACKUP_DIR).rglob("*.md"))
        self.assertEqual(len(saved), 1)
        self.assertIn(half + "\n", saved[0].read_text())
        self.assertEqual(self.cli(refresh, "--short", "--apply"), 0)
        self.assertEqual(self.fetched, [A, A])  # no longer short

    def test_short_takes_a_number_and_the_shortest_first(self):
        ids = {v: self.add(v, "one two", title=f"Talk {v}") for v in (A, B, C)}
        self.finished((A, ids[A], 90), (B, ids[B], 30), (C, ids[C], 160))
        self.lengths(**dict.fromkeys(ids, 60))
        self.captions = dict.fromkeys(ids, vtt("one two"))
        self.assertEqual(self.cli(refresh, "--short", "--fetch"), 0)
        self.assertEqual(self.fetched, [B, A])
        self.assertEqual(self.cli(refresh, "--short", "200", "--fetch"), 0)
        self.assertEqual(self.fetched[2:], [B, A, C])

    def test_short_leaves_out_transcripts_made_with_older_rules(self):
        fid = self.add(A, "one two")
        m = mf.Manifest(self.root / "manifest.json", "F")
        m.record(mf.Entry(A, mf.COMPLETED, "Talk", fid, "captions", 150))
        m.save()
        self.lengths(**{A: 60})
        self.assertEqual(self.cli(refresh, "--short", "--apply"), 0)
        self.assertEqual(self.fetched, [])

    def test_short_leaves_captions_that_really_end_early_and_text_from_audio(self):
        a, b, c = (self.add(v, "one two", title=f"Talk {v}") for v in (A, B, C))
        self.finished((A, a, 2), (B, b, 2, "asr"), (C, c, 2))
        self.lengths(**{A: 600, B: 600})
        self.captions = {A: vtt("one two")}
        before = {k: dict(v) for k, v in self.drive.store.items()}
        self.assertEqual(self.cli(refresh, "--short", "--apply"), 0)
        self.assertEqual((self.fetched, self.drive.store), ([A], before))
        self.assertIn("(1 not judged: no length in the playlist)", self.out.getvalue())

    def test_a_cut_download_never_replaces_a_fuller_transcript(self):
        # 30 words short of 1,000: too few for a lost passage, and over 80%.
        whole = [f"w{n}" for n in range(1000)]
        fid = self.add(A, " ".join(whole))
        before = self.drive.store[fid]["content"]
        for part in (whole[:970], [*whole[:970], "w9"], whole[:999]):
            self.track((A, fid))  # with no rules recorded: a plain refresh takes it
            self.captions = {A: vtt(" ".join(part))}
            self.assertEqual(self.cli(refresh, "--apply"), 4)
            self.assertEqual(self.drive.store[fid]["content"], before)
            self.assertIn("only the first part of the old one", self.entries()[A]["note"])

    def test_captions_that_never_come_whole_leave_the_transcript_alone(self):
        fid = self.add(A, "one two")
        self.finished((A, fid, 2))
        self.lengths(**{A: 600})
        self.captions = {A: fetch.FetchFailed("captions came back incomplete 3 times")}
        before = self.drive.store[fid]["content"]
        self.assertEqual(self.cli(refresh, "--short", "--apply"), 4)
        self.assertEqual(self.drive.store[fid]["content"], before)
        self.assertEqual(self.entries()[A]["status"], mf.COMPLETED)

    def test_short_without_the_playlists_listing_changes_nothing(self):
        fid = self.add(A, "one two")
        self.finished((A, fid, 2))
        for error, code in [
            (fetch.Unavailable("private"), 4),
            (fetch.PlaylistIncomplete("partial"), 4),
            (fetch.RateLimited("429"), 2),
            (fetch.FetchFailed("offline"), 2),
        ]:
            with patch.object(fetch, "durations", side_effect=error):
                self.assertEqual(self.cli(refresh, "--short", "--apply"), code)
        self.assertEqual(self.fetched, [])

    def test_sync_records_the_rules_it_used(self):
        self.captions[A] = vtt("one two three")
        entry, _ = sync.process_one(fetch.Video(A, "Talk"), self.cfg, self.drive, self.docs, False)
        self.assertEqual((entry.status, entry.text_rules), (mf.COMPLETED, clean.TEXT_RULES))


def test_changed_caption_rules_need_a_new_number():
    # A digest of what the cleaner makes of the sample tracks. If a change
    # to clean.py alters it, raise clean.TEXT_RULES, so `refresh` finds the
    # transcripts made before the change, and put the new pair here.
    texts = [
        clean.vtt_to_text(p.read_text(encoding="utf-8"))[0]
        for p in sorted((Path(__file__).parent / "data").glob("*.vtt"))
    ]
    texts.append(clean.vtt_to_text(vtt("&gt;&gt; no, no", "no, not yet", "[Music]"))[0])
    texts.append(clean.vtt_to_text(vtt("&lt;i&gt;so&lt;/i&gt; , the .env file"))[0])
    growing = [
        " ".join("a caption that grows by one word each time".split()[:n]) for n in range(1, 10)
    ]
    texts.append(clean.vtt_to_text(vtt(*growing, growing[-1]))[0])
    digest = hashlib.sha256("\n".join(texts).encode("utf-8")).hexdigest()[:16]
    assert (clean.TEXT_RULES, digest) == (4, "f38897716b995d27")
