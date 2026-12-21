"""
manifest.py - pipeline state, keyed by YouTube video ID.

One JSON file per destination folder. Written incrementally so an
interrupted run resumes rather than restarting.

Statuses:
  completed       - transcript exists in Drive; drive_file_id is set
  format_pending  - the Google Doc exists (drive_file_id is set) but its
                    typography has not been applied yet; the next run
                    styles that same file rather than uploading again
  no_captions     - video has no captions; retried on later runs
  unavailable     - private, deleted, or region-blocked; retried on later runs
  failed          - unexpected error; retried on later runs
  skipped         - left out for good; no command sets this, only a person
                    who edits the manifest

Only 'completed' and 'skipped' suppress reprocessing. Everything else is
retryable, so a video that becomes available later is picked up
automatically.

A manifest is checked when it is read. One from a newer version, or with
an entry that is damaged or filed under another video's ID, is refused
whole: guessing could upload files twice or lose track of them. An entry
marked completed without a Drive file is queued again; if its file is in
the folder after all, sync finds it by the video ID it carries.

Saving is atomic: the new state goes to a temporary file in the same
directory, is flushed to disk, and replaces the old file in one step. If
that fails, the last good manifest is left exactly as it was and the
failure is raised, never reported as a successful save.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from dataclasses import MISSING, asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path

from yt2drive.pipeline import log as plog
from yt2drive.pipeline import paths

log = plog.get("manifest")

# Manifests live in the state directory (see pipeline/paths.py).
BASE_DIR = paths.STATE_DIR
# Windows refuses to replace a file another process has open, such as
# `status` reading the manifest at that moment; the reader is quick.
REPLACE_ATTEMPTS = 5 if os.name == "nt" else 1
REPLACE_PAUSE = 0.2
SCHEMA = 1

COMPLETED = "completed"
FORMAT_PENDING = "format_pending"
NO_CAPTIONS = "no_captions"
UNAVAILABLE = "unavailable"
FAILED = "failed"
SKIPPED = "skipped"
STATUSES = (COMPLETED, FORMAT_PENDING, NO_CAPTIONS, UNAVAILABLE, FAILED, SKIPPED)
NO_FILE = "marked completed without a Drive file; queued again"


def _replace(src: Path, dst: Path) -> None:
    for attempt in range(1, REPLACE_ATTEMPTS + 1):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS:
                raise
            time.sleep(REPLACE_PAUSE)


class ManifestSaveError(Exception):
    """The manifest could not be written. The previous copy is intact."""


class ManifestError(Exception):
    """The manifest cannot be used: unreadable, or kept for another folder.

    A problem of this one manifest and its folder, not of the setup.
    """


# Files kept beside the manifests: on macOS and Windows the state directory
# is the config directory. A manifest saved under one of these names would
# replace the OAuth client, a sign-in token or a settings file. Matched
# against the file name without its extension, ignoring case.
RESERVED_NAMES = re.compile(r"(config|jobs|credentials|token.*|client_secret.*)", re.IGNORECASE)


def manifest_name_problem(name: str) -> str:
    """Why name cannot name a manifest ("" when it can).

    The one rule for --manifest in every command and for job names in
    jobs.toml.
    """
    base = re.split(r"[\\/]", name)[-1]
    if not base.strip():
        return f"{name!r} is not a file name"
    if RESERVED_NAMES.fullmatch(base.split(".", 1)[0]):
        return (
            f"{base!r} is kept beside the manifests (config.toml, jobs.toml, "
            "credentials.json, client_secret*, token*.json); choose another name"
        )
    return ""


def manifest_name(value: str) -> str:
    """argparse type for --manifest: refuses names that would replace another file."""
    problem = manifest_name_problem(value)
    if problem:
        raise argparse.ArgumentTypeError(problem)
    return value


def manifest_path(name: str) -> Path:
    """Where the manifest called name (as given to --manifest) is kept."""
    return BASE_DIR / name


NOT_A_MANIFEST = "not a manifest"


def read_data(path: Path) -> dict:
    """The contents of the manifest file at path, checked to be a manifest.

    Every command reads a manifest through here. Raises ManifestError, with
    a one-line message, when the file cannot be read, is not JSON, is not a
    manifest (a JSON object whose entries are objects), or is one this
    version cannot rely on (see _problem). An entry marked completed without
    a Drive file comes back as failed, so it is done again.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # UnicodeDecodeError is a ValueError
        raise ManifestError(f"Manifest {path} is unreadable: {exc}") from None
    entries = data.get("entries", {}) if isinstance(data, dict) else None
    if not isinstance(entries, dict) or not all(isinstance(e, dict) for e in entries.values()):
        raise ManifestError(
            f"Manifest {path} is unreadable: {NOT_A_MANIFEST}, expected a JSON object "
            "whose entries are objects"
        )
    problem = _problem(data)
    if problem:
        raise ManifestError(f"Manifest {path} is unreadable: {problem}")
    for e in entries.values():
        if e.get("status") == COMPLETED and not e.get("drive_file_id"):
            e["status"], e["note"] = FAILED, NO_FILE
    return data


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Entry:
    video_id: str
    status: str
    title: str = ""
    drive_file_id: str = ""
    source: str = ""  # "captions" | "asr" | "bootstrap"
    word_count: int = 0
    processed_at: str = ""
    last_seen_in_playlist: str = ""
    note: str = ""
    text_rules: int = 0  # clean.TEXT_RULES when the text was made; 0: before it was recorded
    # Where the text came from (from 1.4.7; "" in entries made before, or by
    # bootstrap, which adopts files it did not make). Nothing private, and no
    # caption file is kept: only its checksum.
    caption_lang: str = ""  # the track used: "en", "en-orig", "en-GB", ...
    caption_kind: str = ""  # "human" (a person wrote it), "automatic", or "" if not known
    captions_fetched_at: str = ""  # when the captions were downloaded (UTC)
    captions_sha256: str = ""  # of the caption file as downloaded
    text_sha256: str = ""  # of the transcript's words, single-spaced (format.body_checksum)

    def to_dict(self) -> dict:
        return asdict(self)


ENTRY_FIELDS = {f.name: type(f.default) if f.default != MISSING else str for f in fields(Entry)}


def _problem(data: dict) -> str:
    """Why this version cannot rely on a manifest's contents, or "".

    Manifests from before the schema was recorded have no number; keys this
    version does not know are no problem.
    """
    schema = data.get("schema", SCHEMA)
    if type(schema) is not int or not 1 <= schema <= SCHEMA:
        return (
            f"its schema is {schema!r} and this version reads {SCHEMA}; "
            "if a newer yt2drive wrote it, update yt2drive"
        )
    if not isinstance(data.get("folder_id", ""), str):
        return "its folder_id is not text"
    for vid, e in data.get("entries", {}).items():
        for key, kind in ENTRY_FIELDS.items():
            if key in e and type(e[key]) is not kind:
                return f"entry {vid}: {key} is {e[key]!r}, expected {kind.__name__}"
        if e.get("video_id", vid) != vid:
            return f"entry {vid} is about another video, {e['video_id']}"
        if "status" in e and e["status"] not in STATUSES:
            return f"entry {vid}: unknown status {e['status']!r}"
    return ""


def _entry(raw: dict) -> Entry:
    """An Entry from its saved form; keys this version does not know are skipped."""
    unknown = set(raw) - set(ENTRY_FIELDS)
    if unknown:
        log.debug(f"ignoring unknown manifest keys {sorted(unknown)} for {raw.get('video_id')}")
    return Entry(**{k: v for k, v in raw.items() if k in ENTRY_FIELDS})


class Manifest:
    """Video-ID-keyed state, persisted as JSON."""

    def __init__(self, path: Path, folder_id: str = ""):
        self.path = path
        self.folder_id = folder_id
        self.entries: dict[str, Entry] = {}
        self.created_at = _now()

    @classmethod
    def load_or_new(
        cls, folder_id: str, name: str = "manifest.json", folder_source: str = "config.toml"
    ) -> "Manifest":
        """The manifest for folder_id, or a new one if there is none yet.

        Raises ManifestError when the file cannot be read or belongs to
        another folder. folder_source names where folder_id came from, for
        that message.
        """
        path = manifest_path(name)
        m = cls(path, folder_id)
        if not path.exists():
            return m

        restore = "Restore it from a backup or move it aside, then re-run."
        try:
            data = read_data(path)
        except ManifestError as exc:
            raise ManifestError(f"{exc}\n{restore}") from None
        try:
            entries = {vid: _entry(raw) for vid, raw in data["entries"].items()}
        except (KeyError, TypeError) as exc:
            raise ManifestError(f"Manifest {path} is unreadable: {exc}\n{restore}") from None
        stored_folder = data.get("folder_id", "")
        if stored_folder and folder_id and stored_folder != folder_id:
            raise ManifestError(
                f"Manifest folder mismatch.\n"
                f"  {path.name} is for folder : {stored_folder}\n"
                f"  this run writes to folder : {folder_id} (from {folder_source})\n"
                "Refusing to proceed. Use a separate manifest per folder."
            )
        m.folder_id = stored_folder or folder_id
        m.created_at = data.get("created_at", m.created_at)
        m.entries = entries
        lost = [e.video_id for e in entries.values() if e.status == FAILED and e.note == NO_FILE]
        if lost:
            log.warning(
                f"{len(lost)} entries in {path.name} were marked completed without a Drive "
                f"file and will be done again: {', '.join(lost[:10])}"
                + (" ..." if len(lost) > 10 else "")
            )
        return m

    def save(self) -> None:
        payload = {
            "schema": SCHEMA,
            "folder_id": self.folder_id,
            "created_at": self.created_at,
            "updated_at": _now(),
            "entry_count": len(self.entries),
            "entries": {k: v.to_dict() for k, v in sorted(self.entries.items())},
        }
        data = json.dumps(payload, indent=2)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            paths.ensure_dir(self.path.parent, private=True)
            # Flush and fsync the handle that wrote the data. Windows can only
            # fsync a writable handle, so reopening the file read-only to
            # fsync it fails there. newline="" keeps "\n" on every platform.
            with open(tmp, "w", encoding="utf-8", newline="") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            _replace(tmp, self.path)
        except BaseException as exc:
            # Disk full, permissions, a vanished directory, or Ctrl-C part
            # way through. The old file is untouched and the temporary one
            # is removed. Only an OSError becomes ManifestSaveError, for
            # the caller to handle; anything else (KeyboardInterrupt, a
            # TypeError from a bug) goes on up as it is.
            try:
                tmp.unlink()
            except OSError:
                pass
            if isinstance(exc, OSError):
                raise ManifestSaveError(f"could not save {self.path.name}: {exc}") from exc
            raise

    def is_done(self, video_id: str) -> bool:
        e = self.entries.get(video_id)
        return e is not None and (
            e.status == SKIPPED or (e.status == COMPLETED and bool(e.drive_file_id))
        )

    def get(self, video_id: str) -> Entry | None:
        return self.entries.get(video_id)

    def record(self, entry: Entry) -> None:
        entry.processed_at = entry.processed_at or _now()
        previous = self.entries.get(entry.video_id)
        if previous is not None and not entry.last_seen_in_playlist:
            entry.last_seen_in_playlist = previous.last_seen_in_playlist
        self.entries[entry.video_id] = entry

    def mark_seen(self, video_ids: list[str]) -> None:
        stamp = _now()
        for vid in video_ids:
            if vid in self.entries:
                self.entries[vid].last_seen_in_playlist = stamp

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for e in self.entries.values():
            out[e.status] = out.get(e.status, 0) + 1
        return out
