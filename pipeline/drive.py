"""
drive.py - Google Drive upload and maintenance.

Transcripts are uploaded as plain text (.txt), Markdown (.md), or with a
Google Docs target mime type, which makes Drive convert the text to an
editable document. The text is built
by format.build_document, so the header format lives in exactly one place.
"""

from __future__ import annotations

import io

from googleapiclient.http import MediaIoBaseUpload

from pipeline.resilience import with_retry

DOC_MIME = "application/vnd.google-apps.document"


# file_format -> (extension, upload mime type). A Google Doc has no
# extension: Drive converts the upload and names it by title alone.
FORMATS = {
    "txt": (".txt", "text/plain"),
    "md": (".md", "text/markdown"),
    "gdoc": ("", "text/plain"),
}
MD_MIMES = ("text/markdown", "text/x-markdown")


def file_name(title: str, file_format: str = "txt") -> str:
    """The Drive filename for a transcript title in a given format."""
    ext = FORMATS[file_format][0]
    return title if not ext or title.endswith(ext) else f"{title}{ext}"


def upload_document(drive, folder_id: str, title: str, text: str,
                    as_doc: bool = False, file_format: str = "") -> str:
    """Upload a transcript. Returns the new file ID.

    "txt" uploads plain text and leaves it as plain text, which is what a
    downstream consumer wants: no conversion, readable without a parser.
    "md" uploads the same text as Markdown (front matter plus a heading),
    still plain text on disk but rendered by Markdown-aware tools.
    "gdoc" converts to a Google Doc — readable in a browser and
    formattable, at the cost of exporting it back to text later.

    as_doc=True is the older spelling of file_format="gdoc".
    """
    file_format = file_format or ("gdoc" if as_doc else "txt")
    name = file_name(title, file_format)
    mime = FORMATS[file_format][1]

    def _do():
        media = MediaIoBaseUpload(
            io.BytesIO(text.encode("utf-8")),
            mimetype=mime,
            resumable=False,
        )
        body = {"name": name, "parents": [folder_id]}
        if file_format == "gdoc":
            # Naming the Docs mime type on create is what triggers Drive's
            # conversion. Omitting it keeps the upload as uploaded.
            body["mimeType"] = DOC_MIME
        return drive.files().create(
            body=body, media_body=media, fields="id",
        ).execute()

    return with_retry(_do, label="upload")["id"]


def download_text(drive, file_id: str) -> str:
    """The full text of a plain-text or Markdown file."""
    raw = with_retry(lambda: drive.files().get_media(fileId=file_id).execute(),
                     label="download")
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    return text.lstrip("\ufeff").replace("\r\n", "\n")


def replace_content(drive, file_id: str, text: str, name: str,
                    mime: str) -> None:
    """Overwrite a file's content and name in place. The file ID, and so
    every link to it, is unchanged; Drive keeps the old revision."""
    def _do():
        media = MediaIoBaseUpload(io.BytesIO(text.encode("utf-8")),
                                  mimetype=mime, resumable=False)
        return drive.files().update(
            fileId=file_id, body={"name": name, "mimeType": mime},
            media_body=media, fields="id",
        ).execute()
    with_retry(_do, label="replace")


def get_name(drive, file_id: str) -> str:
    return drive.files().get(fileId=file_id, fields="name").execute()["name"]


def rename(drive, file_id: str, new_title: str, as_doc: bool = False,
           file_format: str = "") -> None:
    """Rename the Drive file.

    A Markdown file also carries the title in its front matter and heading,
    so it is rewritten in place to match; a plain-text file keeps its old
    in-body Title line (rewriting it is not worth a re-upload).
    """
    file_format = file_format or ("gdoc" if as_doc else "txt")
    name = file_name(new_title, file_format)
    if file_format == "md":
        from pipeline import format as fmt
        fields, body = fmt.split_document(download_text(drive, file_id))
        if fields:
            text = fmt.build_markdown(new_title, fields.get("Video ID", ""),
                                      body, fields.get("Source", ""))
            replace_content(drive, file_id, text, name, FORMATS["md"][1])
            return
    with_retry(lambda: drive.files().update(
        fileId=file_id, body={"name": name}).execute(), label="rename")


def update_title_line(docs_api, file_id: str, old_title: str, new_title: str) -> None:
    """Replace the header's Title: line to match a renamed document."""
    if old_title == new_title:
        return
    docs_api.documents().batchUpdate(
        documentId=file_id,
        body={"requests": [{"replaceAllText": {
            "containsText": {"text": f"Title: {old_title}", "matchCase": True},
            "replaceText": f"Title: {new_title}",
        }}]},
    ).execute()


def list_docs(drive, folder_id: str, with_created: bool = False) -> list[dict]:
    """Every Google Doc in a folder, paginated.

    Lived in two places before — bootstrap and dedupe each had a copy —
    which is one copy too many for a Drive operation.
    """
    fields = ("nextPageToken, files(id,name,mimeType,modifiedTime"
              + (",createdTime" if with_created else "") + ")")
    docs, token = [], None
    while True:
        resp = with_retry(lambda: drive.files().list(
            q=(f"'{folder_id}' in parents and trashed = false and ("
               "mimeType = 'application/vnd.google-apps.document' or "
               "mimeType = 'text/plain' or "
               "mimeType = 'text/markdown' or mimeType = 'text/x-markdown')"),
            fields=fields,
            pageSize=200,
            pageToken=token,
        ).execute(), label="list")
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
            lambda: drive.files().get(fileId=file_id, fields="mimeType").execute(),
            label="meta")["mimeType"]

    if mime != DOC_MIME:
        return download_text(drive, file_id)

    raw = with_retry(
        lambda: drive.files().export(fileId=file_id,
                                     mimeType="text/plain").execute(),
        label="export")
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    return text.lstrip("\ufeff").replace("\r\n", "\n")


def read_header(drive, docs_api, file_id: str, mime: str = "",
                max_chars: int = 900) -> str:
    """The leading text of a transcript, whichever format it is stored in.
    max_chars=0 returns the whole text."""
    text = read_text(drive, file_id, mime)
    return text[:max_chars] if max_chars else text
