"""
drive.py - Google Drive upload and maintenance.

Transcripts are uploaded as plain text (.txt), Markdown, or with a
Google Docs target mime type, which makes Drive convert the text to an
editable document. The text is built
by format.build_document, so the header format lives in exactly one place.
"""

from __future__ import annotations

import io
import time

from googleapiclient.http import MediaIoBaseUpload

from yt2drive.pipeline import log as plog
from yt2drive.pipeline.resilience import (
    STORAGE_FULL,
    QuotaExhausted,
    is_rate_limit,
    is_storage_full,
    is_transient,
    with_retry,
)

log = plog.get("drive")

# Every file this tool creates carries its video ID as a private app
# property (visible only to this OAuth client). A create can commit on
# Google's side and still fail on ours (a dropped connection, a 503 after
# the write); the tag is how the next attempt finds that file instead of
# making a second copy. Google does not offer pre-generated IDs for files
# converted to Docs, so a stored tag is the portable choice.
APP_VIDEO_KEY = "ytptVideoId"
RECHECKS = 3  # listings to try before concluding a create did not land
RECHECK_DELAY = 2.0
CREATE_ATTEMPTS = 3
# The destination may be in a shared drive. Without these, Drive answers
# 404 for its files and leaves them out of listings; in My Drive they
# change nothing.
LIST_ALL_DRIVES = {"supportsAllDrives": True, "includeItemsFromAllDrives": True}


def q_literal(value: str) -> str:
    """value as a quoted string literal for a Drive query (q=)."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _maybe_committed(exc: Exception) -> bool:
    return (
        is_transient(exc)
        or isinstance(exc, (OSError, TimeoutError))
        or getattr(exc, "status", 0) in (500, 502, 503, 504)
    )


class AmbiguousUpload(Exception):
    """More than one app-created file claims the same video. Needs review."""


DOC_MIME = "application/vnd.google-apps.document"


# file_format -> (extension, upload mime type). A Google Doc and a Markdown
# file have no extension: Drive stores the type itself. A Markdown file is
# named "Markdown: TITLE" instead (MD_PREFIX).
FORMATS = {
    "txt": (".txt", "text/plain"),
    "md": ("", "text/markdown"),
    "gdoc": ("", "text/plain"),
}
MD_MIMES = ("text/markdown", "text/x-markdown")
MD_PREFIX = "Markdown: "


def file_name(title: str, file_format: str = "txt") -> str:
    """The Drive filename for a transcript title in a given format."""
    if file_format == "md":
        return f"{MD_PREFIX}{title}"
    ext = FORMATS[file_format][0]
    return title if not ext or title.endswith(ext) else f"{title}{ext}"


def find_uploaded(drive, folder_id: str, video_id: str) -> list[dict]:
    """Files in the folder that this tool created for this video."""
    q = (
        f"{q_literal(folder_id)} in parents and trashed = false and appProperties has "
        f"{{ key={q_literal(APP_VIDEO_KEY)} and value={q_literal(video_id)} }}"
    )
    resp = with_retry(
        lambda: (
            drive.files()
            .list(q=q, fields="files(id,name,mimeType)", pageSize=10, **LIST_ALL_DRIVES)
            .execute()
        ),
        label="reconcile",
    )
    return resp.get("files", [])


def upload_document(
    drive,
    folder_id: str,
    title: str,
    text: str,
    file_format: str = "txt",
    video_id: str = "",
) -> str:
    """Upload a transcript. Returns the new file ID.

    "txt" uploads plain text and leaves it as plain text, which is what a
    downstream consumer wants: no conversion, readable without a parser.
    "md" uploads the same text as Markdown (front matter plus a heading),
    still plain text on disk but rendered by Markdown-aware tools.
    "gdoc" converts to a Google Doc: readable in a browser and
    formattable, at the cost of exporting it back to text later.

    With a video_id, a failed create is never blindly retried: the folder
    is checked for a file already created for that video first. One match
    is the file; several stop for review (AmbiguousUpload); none, after a
    few rechecks, allows another attempt only for a transient error. A
    rate limit or quota that still refuses the last attempt, or a full
    Drive, raises QuotaExhausted, as with_retry does, so the run stops
    instead of failing every video after it against the same limit.
    """
    file_format = file_format or "txt"
    name = file_name(title, file_format)
    mime = FORMATS[file_format][1]

    def _create():
        media = MediaIoBaseUpload(
            io.BytesIO(text.encode("utf-8")),
            mimetype=mime,
            resumable=False,
        )
        body = {"name": name, "parents": [folder_id]}
        if video_id:
            body["appProperties"] = {APP_VIDEO_KEY: video_id}
        if file_format == "gdoc":
            # Naming the Docs mime type on create is what triggers Drive's
            # conversion. Omitting it keeps the upload as uploaded.
            body["mimeType"] = DOC_MIME
        return (
            drive.files()
            .create(
                body=body,
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            )
            .execute()["id"]
        )

    if not video_id:
        return with_retry(_create, label="upload")

    for attempt in range(1, CREATE_ATTEMPTS + 1):
        try:
            return _create()
        except Exception as exc:
            # The create may have committed. Look before trying again. A
            # transient or network error is the likely "committed but the
            # reply was lost" case, so it gets delayed rechecks; anything
            # else gets one look.
            for check in range(RECHECKS if _maybe_committed(exc) else 1):
                found = find_uploaded(drive, folder_id, video_id)
                if len(found) == 1:
                    log.warning(
                        f"        upload reported an error, but the file was "
                        f"created; using it ({found[0]['id']})"
                    )
                    return found[0]["id"]
                if len(found) > 1:
                    raise AmbiguousUpload(
                        f"{len(found)} files already created for this video ({video_id}); "
                        "review the folder before retrying"
                    ) from exc
                if check < RECHECKS - 1:
                    time.sleep(RECHECK_DELAY * (check + 1))
            if is_storage_full(exc):
                raise QuotaExhausted(STORAGE_FULL) from exc
            if attempt == CREATE_ATTEMPTS and is_rate_limit(exc):
                raise QuotaExhausted(
                    f"rate limited after {CREATE_ATTEMPTS} upload attempts; stopping so "
                    "the manifest stays accurate and the run can resume"
                ) from exc
            if not _maybe_committed(exc) or attempt == CREATE_ATTEMPTS:
                raise
            time.sleep(RECHECK_DELAY * attempt)
    raise AssertionError("unreachable")


def apply_typography(docs_api, file_id: str) -> None:
    """Set the house typography (format.typography_requests) on a Doc.

    The range runs from the first character to just before the body's
    final newline, which the Docs API does not allow a style range to
    include. Safe to repeat: it sets values rather than adding to them.
    """
    doc = with_retry(
        lambda: docs_api.documents().get(documentId=file_id).execute(), label="docs get"
    )
    content = doc.get("body", {}).get("content", [])
    end = max((el.get("endIndex", 0) for el in content), default=0) - 1
    if end <= 1:
        return
    from yt2drive.pipeline import format as fmt

    with_retry(
        lambda: (
            docs_api.documents()
            .batchUpdate(
                documentId=file_id,
                body={"requests": fmt.typography_requests(end)},
            )
            .execute()
        ),
        label="typography",
    )


def download_text(drive, file_id: str) -> str:
    """The full text of a plain-text or Markdown file."""
    raw = with_retry(
        lambda: drive.files().get_media(fileId=file_id, supportsAllDrives=True).execute(),
        label="download",
    )
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    return text.lstrip("\ufeff").replace("\r\n", "\n")


def replace_content(drive, file_id: str, text: str, name: str, mime: str) -> None:
    """Overwrite a file's content and name in place. The file ID, and so
    every link to it, is unchanged; Drive keeps the old revision."""

    def _do():
        media = MediaIoBaseUpload(io.BytesIO(text.encode("utf-8")), mimetype=mime, resumable=False)
        return (
            drive.files()
            .update(
                fileId=file_id,
                body={"name": name, "mimeType": mime},
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            )
            .execute()
        )

    with_retry(_do, label="replace")


def rename(drive, file_id: str, new_title: str, file_format: str = "txt") -> None:
    """Rename the Drive file and keep the title in its header in step.

    A plain-text or Markdown file carries the title in its header (and a
    Markdown file in its heading too), and rename-to-titles names
    files from that header, so the header is rewritten in place in the
    same update as the name. A Google Doc's header is updated separately
    (update_title_line), through the Docs API. A file with no recognisable
    header is only renamed.
    """
    file_format = file_format or "txt"
    name = file_name(new_title, file_format)
    if file_format in ("txt", "md"):
        from yt2drive.pipeline import format as fmt

        text = fmt.retitle(download_text(drive, file_id), new_title)
        if text is not None:
            replace_content(drive, file_id, text, name, FORMATS[file_format][1])
            return
    with_retry(
        lambda: (
            drive.files()
            .update(fileId=file_id, body={"name": name}, supportsAllDrives=True)
            .execute()
        ),
        label="rename",
    )


def update_title_line(docs_api, file_id: str, old_title: str, new_title: str) -> bool:
    """Replace the header's Title: line to match a renamed document.

    Only the header line is changed. A find-and-replace over the whole
    document would also rewrite the same words if they appear in the
    transcript itself. Returns False, changing nothing, when the header
    line is not there as expected (for example, edited by hand).

    Safe to retry: each attempt reads the document again and works out
    the edit from what is there now. If an earlier attempt's edit landed
    but its reply was lost, the line already reads new_title and nothing
    more is sent. The edit names the revision it was worked out from, so
    the Docs API refuses it if the document changed in between.
    """
    if old_title == new_title:
        return True
    want, have = f"Title: {new_title}", f"Title: {old_title}"

    def attempt() -> bool:
        doc = docs_api.documents().get(documentId=file_id).execute()
        for el in doc.get("body", {}).get("content", [])[:8]:
            runs = el.get("paragraph", {}).get("elements", [])
            text = "".join(r.get("textRun", {}).get("content", "") for r in runs).rstrip("\n")
            if text == want:
                return True
            if text != have:
                continue
            start = el["startIndex"] + len("Title: ")
            end = el["endIndex"] - 1  # keep the paragraph's newline
            requests = [{"insertText": {"location": {"index": start}, "text": new_title}}]
            if end > start:  # the Docs API rejects an empty range
                requests.insert(
                    0, {"deleteContentRange": {"range": {"startIndex": start, "endIndex": end}}}
                )
            body: dict = {"requests": requests}
            if doc.get("revisionId"):
                body["writeControl"] = {"requiredRevisionId": doc["revisionId"]}
            docs_api.documents().batchUpdate(documentId=file_id, body=body).execute()
            return True
        return False

    return with_retry(attempt, label="title")


def list_docs(drive, folder_id: str, with_created: bool = False) -> list[dict]:
    """Every transcript file in a folder (Google Docs, plain text and Markdown), paginated."""
    fields = (
        "nextPageToken, files(id,name,mimeType,modifiedTime,appProperties"
        + (",createdTime" if with_created else "")
        + ")"
    )
    docs, token = [], None
    while True:
        resp = with_retry(
            lambda: (
                drive.files()
                .list(
                    q=(
                        f"{q_literal(folder_id)} in parents and trashed = false and ("
                        "mimeType = 'application/vnd.google-apps.document' or "
                        "mimeType = 'text/plain' or "
                        "mimeType = 'text/markdown' or mimeType = 'text/x-markdown')"
                    ),
                    fields=fields,
                    pageSize=200,
                    pageToken=token,
                    **LIST_ALL_DRIVES,
                )
                .execute()
            ),
            label="list",
        )
        docs.extend(resp.get("files", []))
        token = resp.get("nextPageToken")
        if not token:
            return docs


def read_text(drive, file_id: str, mime: str = "") -> str:
    """The full text of a transcript, whichever format it is stored in.

    A plain-text or Markdown file is a media download; a Google Doc has to
    be exported. Using the wrong call fails (export of a .txt) or returns
    the wrong thing, so every reader goes through here.
    """
    if not mime:
        mime = with_retry(
            lambda: (
                drive.files()
                .get(fileId=file_id, fields="mimeType", supportsAllDrives=True)
                .execute()
            ),
            label="meta",
        )["mimeType"]

    if mime != DOC_MIME:
        return download_text(drive, file_id)

    raw = with_retry(
        lambda: drive.files().export(fileId=file_id, mimeType="text/plain").execute(),
        label="export",
    )
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    return text.lstrip("\ufeff").replace("\r\n", "\n")


def read_header(drive, file_id: str, mime: str = "", max_chars: int = 900) -> str:
    """The leading text of a transcript, whichever format it is stored in.
    max_chars=0 returns the whole text."""
    text = read_text(drive, file_id, mime)
    return text[:max_chars] if max_chars else text
