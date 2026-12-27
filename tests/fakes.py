"""In-memory stand-ins for the Drive and Docs clients.

Enough of the googleapiclient surface for this project's calls, with the
rules that matter enforced: plain-text and Markdown files are read with
get_media, Google Docs only with export; a trashed file drops out of
listings; every write bumps modifiedTime. No network, no credentials.

Failure hooks let a test make the next create, style or read fail in a
chosen way, including "the create committed but the response was lost".
"""

from __future__ import annotations

import copy
import itertools
import json
import re

import httplib2
from googleapiclient.errors import HttpError

DOC_MIME = "application/vnd.google-apps.document"


class FakeHttpError(HttpError):
    """A real googleapiclient HttpError, so the retry code treats it as one."""

    def __init__(self, status: int, message: str, reason: str = ""):
        error: dict = {"code": status, "message": message}
        if reason:
            error["errors"] = [{"reason": reason, "message": message}]
        body = json.dumps({"error": error}).encode("utf-8")
        super().__init__(httplib2.Response({"status": status}), body)
        self.status = status


class _Req:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


def _media_bytes(media) -> bytes:
    fd = getattr(media, "_fd", None)
    if fd is None:
        return b""
    fd.seek(0)
    return fd.read()


class FakeDrive:
    def __init__(self):
        self.store: dict[str, dict] = {}
        self._ids = (f"f{n}" for n in itertools.count(1))
        self._clock = itertools.count(1)
        self.creates = 0
        self.trashed: list[str] = []
        # Hooks: callables (or None) consulted on the next matching call.
        self.fail_create_after_commit = 0  # N creates commit, then raise
        self.fail_create = 0  # N creates raise before committing
        self.folders = {"F": "Sample folder"}
        # method name ("get", "list", "create") -> exceptions raised by its next calls
        self.faults: dict[str, list[Exception]] = {}
        # files.list pages as Drive does: at most pageSize files (100 when
        # not given, capped here), then a nextPageToken for the rest.
        self.max_page_size = 1000
        self.list_calls = 0

    def _fault(self, method):
        pending = self.faults.get(method)
        if pending:
            raise pending.pop(0)

    # -- helpers for tests -------------------------------------------------
    def add(self, name, content, mime="text/plain", folder="F", fid=None, props=None):
        fid = fid or next(self._ids)
        self.store[fid] = {
            "id": fid,
            "name": name,
            "mimeType": mime,
            "parents": [folder],
            "trashed": False,
            "content": content,
            "appProperties": dict(props or {}),
            "modifiedTime": self._stamp(),
        }
        self.store[fid]["createdTime"] = self.store[fid]["modifiedTime"]
        return fid

    def live(self, folder="F"):
        return [f for f in self.store.values() if folder in f["parents"] and not f["trashed"]]

    def _stamp(self):
        return f"2026-12-16T00:00:{next(self._clock):02d}Z"

    # -- API surface -------------------------------------------------------
    def files(self):
        return _Files(self)

    def about(self):
        return _About()


class _About:
    def get(self, fields=None):
        return _Req(lambda: {"user": {"emailAddress": "tester@example.com"}})


class _Files:
    def __init__(self, d: FakeDrive):
        self.d = d

    def _meta(self, fid):
        if fid in self.d.folders:
            return {
                "id": fid,
                "name": self.d.folders[fid],
                "mimeType": "application/vnd.google-apps.folder",
                "capabilities": {"canAddChildren": True, "canEdit": True},
            }
        if fid not in self.d.store:
            raise FakeHttpError(404, f"File not found: {fid}")
        f = self.d.store[fid]
        return {
            k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
            for k, v in f.items()
            if k != "content"
        }

    def get(self, fileId, fields=None, **_):
        def run():
            self.d._fault("get")
            return self._meta(fileId)

        return _Req(run)

    def get_media(self, fileId, **_):
        def run():
            f = self.d.store[fileId]
            if f["mimeType"] == DOC_MIME:
                raise FakeHttpError(
                    403, "Only files with binary content can be downloaded. Use Export"
                )
            return f["content"].encode("utf-8")

        return _Req(run)

    def export(self, fileId, mimeType, **_):
        def run():
            f = self.d.store[fileId]
            if f["mimeType"] != DOC_MIME:
                raise FakeHttpError(403, "Export only supports Docs Editors files")
            return f["content"].encode("utf-8")

        return _Req(run)

    def list(self, q="", fields=None, pageSize=None, pageToken=None, **_):
        def run():
            self.d._fault("list")
            self.d.list_calls += 1
            folder = re.search(r"'([^']+)' in parents", q).group(1)
            prop = re.search(r"appProperties has \{ key='([^']+)' and value='([^']+)' \}", q)
            mimes = re.findall(r"mimeType = '([^']+)'", q)
            out = []
            for f in self.d.live(folder):
                if prop and f["appProperties"].get(prop.group(1)) != prop.group(2):
                    continue
                if mimes and f["mimeType"] not in mimes:
                    continue
                keys = ["id", "name", "mimeType", "modifiedTime", "appProperties"]
                if fields and "createdTime" in fields:
                    keys.append("createdTime")
                out.append({k: f[k] for k in keys})
            size = min(pageSize or 100, self.d.max_page_size)
            start = int(pageToken or 0)
            page: dict = {"files": out[start : start + size]}
            if start + size < len(out):
                page["nextPageToken"] = str(start + size)
            return page

        return _Req(run)

    def create(self, body, media_body=None, fields=None, **_):
        def run():
            self.d._fault("create")
            if self.d.fail_create:
                self.d.fail_create -= 1
                raise FakeHttpError(500, "backend error before commit")
            self.d.creates += 1
            content = _media_bytes(media_body).decode("utf-8")
            fid = self.d.add(
                body["name"],
                content,
                mime=body.get("mimeType") or getattr(media_body, "_mimetype", "text/plain"),
                folder=body["parents"][0],
                props=body.get("appProperties"),
            )
            if self.d.fail_create_after_commit:
                self.d.fail_create_after_commit -= 1
                raise FakeHttpError(503, "connection reset after the file was created")
            return {"id": fid}

        return _Req(run)

    def update(self, fileId, body=None, media_body=None, fields=None, **_):
        def run():
            f = self.d.store[fileId]
            body_ = body or {}
            if body_.get("trashed"):
                f["trashed"] = True
                self.d.trashed.append(fileId)
            if "name" in body_:
                f["name"] = body_["name"]
            if "mimeType" in body_:
                f["mimeType"] = body_["mimeType"]
            if media_body is not None:
                f["content"] = _media_bytes(media_body).decode("utf-8")
            if "appProperties" in body_:
                f["appProperties"].update(body_["appProperties"])
            f["modifiedTime"] = self.d._stamp()
            return {"id": fileId}

        return _Req(run)


# The NORMAL_TEXT named style of a Doc converted from plain text. Body
# paragraphs inherit every property they leave unset from it.
CONVERTED_NORMAL_TEXT = {
    "namedStyleType": "NORMAL_TEXT",
    "paragraphStyle": {
        "namedStyleType": "NORMAL_TEXT",
        "lineSpacing": 115,
        "spaceAbove": {"unit": "PT"},
        "spaceBelow": {"magnitude": 8, "unit": "PT"},
    },
    "textStyle": {
        "weightedFontFamily": {"fontFamily": "Arial", "weight": 400},
        "fontSize": {"magnitude": 11, "unit": "PT"},
    },
}


class FakeDocs:
    """Docs API: get returns a body whose end index tracks the text.

    Each Doc is one paragraph with one text run. Its explicit paragraph
    and text styles start empty (inherited from NORMAL_TEXT) and change
    only through updateParagraphStyle and updateTextStyle requests.
    """

    def __init__(self, drive: FakeDrive):
        self.drive = drive
        self.batches: list[tuple[str, list]] = []
        self.fail_style = 0
        self.named_styles = [copy.deepcopy(CONVERTED_NORMAL_TEXT)]
        self.styles: dict[str, dict[str, dict]] = {}

    def style(self, document_id: str) -> dict[str, dict]:
        return self.styles.setdefault(document_id, {"paragraph": {}, "text": {}})

    def documents(self):
        return _Documents(self)


def _apply_fields(style: dict, given: dict, fields: str) -> None:
    """A fields mask: a named field takes the given value, or is cleared."""
    for name in fields.split(","):
        name = name.strip()
        if name in given:
            style[name] = copy.deepcopy(given[name])
        else:
            style.pop(name, None)


class _Documents:
    def __init__(self, docs: FakeDocs):
        self.docs = docs

    def get(self, documentId, **_):
        def run():
            text = self.docs.drive.store[documentId]["content"]
            # A Doc body starts at index 1 and ends with a newline that
            # cannot be styled past; endIndex counts UTF-16 code units.
            end = 1 + len(text.encode("utf-16-le")) // 2 + (0 if text.endswith("\n") else 1)
            style = self.docs.style(documentId)
            return {
                "namedStyles": {"styles": copy.deepcopy(self.docs.named_styles)},
                "body": {
                    "content": [
                        {"endIndex": 1, "sectionBreak": {}},
                        {
                            "startIndex": 1,
                            "endIndex": end,
                            "paragraph": {
                                "paragraphStyle": {
                                    "namedStyleType": "NORMAL_TEXT",
                                    **copy.deepcopy(style["paragraph"]),
                                },
                                "elements": [
                                    {
                                        "startIndex": 1,
                                        "endIndex": end,
                                        "textRun": {
                                            "content": text,
                                            "textStyle": copy.deepcopy(style["text"]),
                                        },
                                    }
                                ],
                            },
                        },
                    ]
                },
            }

        return _Req(run)

    def batchUpdate(self, documentId, body, **_):
        def run():
            if self.docs.fail_style:
                self.docs.fail_style -= 1
                # A permanent error, which with_retry does not retry, so
                # the run records format_pending.
                raise FakeHttpError(400, "styling rejected")
            self.docs.batches.append((documentId, body["requests"]))
            style = self.docs.style(documentId)
            for req in body["requests"]:
                if "updateTextStyle" in req:
                    r = req["updateTextStyle"]
                    _apply_fields(style["text"], r["textStyle"], r["fields"])
                elif "updateParagraphStyle" in req:
                    r = req["updateParagraphStyle"]
                    _apply_fields(style["paragraph"], r["paragraphStyle"], r["fields"])
            return {}

        return _Req(run)
