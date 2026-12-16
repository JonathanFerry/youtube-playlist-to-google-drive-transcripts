"""drive.update_title_line: the Google Doc header edit is safe to retry."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from tests.fakes import FakeHttpError
from yt2drive.pipeline import drive as drive_mod
from yt2drive.pipeline import resilience


class LineDocs:
    """A Doc with one paragraph per line that applies text edits.

    fail_after_commit makes the next N batchUpdates apply their edit and
    then raise 503, as when the reply is lost; fail_before_commit makes
    them raise without applying it.
    """

    def __init__(self, text: str):
        self.text = text
        self.revision = 1
        self.sent: list[dict] = []
        self.fail_after_commit = 0
        self.fail_before_commit = 0

    def documents(self):
        return self

    def get(self, documentId):
        return _Run(self._get)

    def batchUpdate(self, documentId, body):
        return _Run(lambda: self._update(body))

    def _get(self):
        paras, index = [], 1
        for line in self.text.splitlines(keepends=True):
            paras.append(
                {
                    "startIndex": index,
                    "endIndex": index + len(line),
                    "paragraph": {"elements": [{"textRun": {"content": line}}]},
                }
            )
            index += len(line)
        return {"revisionId": f"r{self.revision}", "body": {"content": paras}}

    def _update(self, body):
        self.sent.append(body)
        if self.fail_before_commit:
            self.fail_before_commit -= 1
            raise FakeHttpError(503, "backend error before commit")
        required = body.get("writeControl", {}).get("requiredRevisionId")
        if required and required != f"r{self.revision}":
            raise FakeHttpError(400, "The document was modified")
        text = self.text
        for r in body["requests"]:
            if "deleteContentRange" in r:
                span = r["deleteContentRange"]["range"]
                text = text[: span["startIndex"] - 1] + text[span["endIndex"] - 1 :]
            if "insertText" in r:
                i = r["insertText"]["location"]["index"]
                text = text[: i - 1] + r["insertText"]["text"] + text[i - 1 :]
        self.text = text
        self.revision += 1
        if self.fail_after_commit:
            self.fail_after_commit -= 1
            raise FakeHttpError(503, "reply lost after the edit was made")
        return {}


class _Run:
    def __init__(self, fn):
        self.execute = fn


HEADER = "Title: Old\nVideo ID: aaaaaaaaaaa\n" + "-" * 60 + "\nTitle: Old, in the body.\n"


class TitleLine(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(resilience.time, "sleep"))

    def test_a_lost_reply_is_not_applied_twice(self):
        docs = LineDocs(HEADER)
        docs.fail_after_commit = 1
        self.assertTrue(drive_mod.update_title_line(docs, "d", "Old", "A Much Longer Title"))
        self.assertEqual(
            docs.text, HEADER.replace("Title: Old\n", "Title: A Much Longer Title\n", 1)
        )
        self.assertEqual(len(docs.sent), 1)

    def test_a_failure_before_the_edit_is_retried(self):
        docs = LineDocs(HEADER)
        docs.fail_before_commit = 2
        self.assertTrue(drive_mod.update_title_line(docs, "d", "Old", "New"))
        self.assertEqual(docs.text.splitlines()[0], "Title: New")
        self.assertEqual(docs.text.splitlines()[3], "Title: Old, in the body.")
        self.assertEqual(len(docs.sent), 3)

    def test_the_edit_names_the_revision_it_was_worked_out_from(self):
        docs = LineDocs(HEADER)
        drive_mod.update_title_line(docs, "d", "Old", "New")
        self.assertEqual(docs.sent[0]["writeControl"], {"requiredRevisionId": "r1"})

    def test_an_edit_already_made_sends_nothing(self):
        docs = LineDocs(HEADER.replace("Title: Old\n", "Title: New\n", 1))
        self.assertTrue(drive_mod.update_title_line(docs, "d", "Old", "New"))
        self.assertEqual(docs.sent, [])

    def test_a_hand_edited_header_is_left_alone(self):
        docs = LineDocs(HEADER.replace("Title: Old\n", "Title: Mine\n", 1))
        self.assertFalse(drive_mod.update_title_line(docs, "d", "Old", "New"))
        self.assertEqual(docs.sent, [])
