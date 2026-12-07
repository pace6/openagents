# -*- coding: utf-8 -*-
"""
Changing the team's Files: folders, a file put into a folder, a download
from a URL, moving, and the trash.

The REST API (app/routers/files.py) and the bots' tools
(app/services/bot_files.py) both go through here, so a bot meets what a
person meets: the size limit, the safe names, the URL download's checks, the
"(2)" name beside a taken one, and the trash rather than deleting.

Folders are a path prefix on FileRecord.filename, not rows; an empty folder
is kept alive by a zero-byte ".keep" record.

Who may: the caller passes `may_act` (and, where a record may be unseen,
`may_read`), built from the access model's `act` and `read` rights: the web's
routes for the person or agent calling (routers/files.py), the bots' tools
for the bot (bot_files). A record the caller may not read is treated as not
there; a change touching any record it may not act on is refused whole (403)
and the caller rolls back, so nothing is half done. A machine credential
without an agent passes every check, as everywhere in the access model.
"""

import uuid
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional
from urllib.parse import urlparse

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import config
from app.file_types import kind_for
from app.models import FileRecord
from app.net_security import OUTBOUND_USER_AGENT, UnsafeURLError, safe_fetch
from app.services.public_shares import move_file_links, revoke_file_links
from app.storage import get_file_store
from app.business.owned_changes import FileChange, FileChangeKind

KEEP_FILE = ".keep"
CONFLICT_MODES = ("rename", "replace", "error")
DOWNLOAD_TIMEOUT_SECONDS = 30.0

MayAct = Optional[Callable[[FileRecord], bool]]


class Refused(Exception):
    """A change Files turns down, with its HTTP status and what a client reads."""

    def __init__(self, status: int, message: str, data: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.data = data


# ---------------------------------------------------------------------------
# Names and folders
# ---------------------------------------------------------------------------

def basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def dirname(path: str) -> str:
    """The folder a path lives in — '' for a file at the root."""
    return path.rsplit("/", 1)[0] if "/" in path else ""


def normalize_folder_path(path: str) -> Optional[str]:
    """Strip stray slashes and reject anything that could escape the workspace."""
    cleaned = (path or "").strip().strip("/")
    if not cleaned:
        return None
    segments = cleaned.split("/")
    for segment in segments:
        if not segment or segment in (".", "..") or "\\" in segment:
            return None
    return "/".join(segments)


def sanitize_upload_name(raw: str) -> Optional[str]:
    """
    A safe leaf name, or None if there isn't one.

    Browsers send bare names, but a client can send anything — the folder comes
    from `path`, so any directory part here is dropped rather than trusted.
    """
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    if not name or name in (".", "..") or name == KEEP_FILE:
        return None
    return name


def next_free_name(taken: set, folder: str, name: str) -> str:
    """`report.pdf` → `report (2).pdf` → `report (3).pdf`, the way Finder does."""
    def full(leaf: str) -> str:
        return f"{folder}/{leaf}" if folder else leaf

    if full(name) not in taken:
        return full(name)

    stem, dot, ext = name.rpartition(".")
    if not stem:
        # A dotfile like ".env" has no stem — suffix the whole name instead of
        # producing " (2).env".
        stem, dot, ext = name, "", ""
    suffix = f".{ext}" if dot else ""

    counter = 2
    while True:
        candidate = full(f"{stem} ({counter}){suffix}")
        if candidate not in taken:
            return candidate
        counter += 1


def folder_records(db: Session, workspace_id: str, path: str) -> list:
    """Every active record inside `path` (at any depth)."""
    return list(
        db.execute(
            select(FileRecord)
            .where(FileRecord.workspace_id == workspace_id)
            .where(FileRecord.status == "active")
            # autoescape: `startswith` compiles to LIKE, where `_` matches any
            # single character — and "uploaded_files/" is a real folder here.
            .where(FileRecord.filename.startswith(f"{path}/", autoescape=True))
        ).scalars().all()
    )


def folder_named(db: Session, workspace_id: str, path: str) -> Optional[str]:
    """The existing folder at `path`, its letter case aside: its own path, or None."""
    if not path:
        return None
    # Compared with `=`, not LIKE: SQLite's LIKE ignores letter case.
    if db.execute(select(FileRecord.id).where(
            FileRecord.workspace_id == workspace_id, FileRecord.status == "active",
            func.substr(FileRecord.filename, 1, len(path) + 1) == f"{path}/").limit(1)).first():
        return path
    hit = db.execute(select(FileRecord.filename).where(
        FileRecord.workspace_id == workspace_id, FileRecord.status == "active",
        func.lower(FileRecord.filename).startswith(f"{path.lower()}/", autoescape=True)).limit(1)).scalar()
    return hit[:len(path)] if hit else None


def active_names(db: Session, workspace_id: str) -> set:
    return set(db.execute(
        select(FileRecord.filename)
        .where(FileRecord.workspace_id == workspace_id)
        .where(FileRecord.status == "active")
    ).scalars().all())


def too_large_message() -> str:
    return f"File too large. Maximum size: {config.MAX_FILE_SIZE // (1024 * 1024)}MB"


def check_size(data: bytes) -> None:
    if len(data) > config.MAX_FILE_SIZE:
        raise Refused(400, too_large_message(), {"error_code": "too_large"})


def _check_act(records: Iterable[FileRecord], may_act: MayAct, what: str) -> None:
    """Refuse (403) when the caller may not act on one of `records`. A `.keep`
    is the folder itself, shared structure with no content (make_folder makes
    it public): one a person wrote by hand as private must not lock the folder."""
    if may_act is None:
        return
    blocked = sum(1 for r in records if basename(r.filename) != KEEP_FILE and not may_act(r))
    if blocked:
        raise Refused(403, f"You cannot change {blocked} of the files in {what}" if what != "this file"
                      else "No access to this file", {"error_code": "no_access"})


def existing_folder(db: Session, workspace_id: str, path: str, *, may_read: MayAct = None,
                    may_act: MayAct = None) -> list:
    """Every active record in the folder `path`, for a change to all of them.

    Not found (404) when there is none the caller may read, as if the folder
    were not there; refused (403) when there is one, seen or not, the caller
    may not act on: a folder changes whole or not at all.
    """
    records = folder_records(db, workspace_id, path)
    if not records or (may_read is not None and not any(may_read(r) for r in records)):
        raise Refused(404, f'Folder "{path}" not found')
    _check_act(records, may_act, "this folder")
    return records


# ---------------------------------------------------------------------------
# Folders
# ---------------------------------------------------------------------------

def make_folder(db: Session, workspace_id: str, path: str, *, source: str, owner: Optional[str]) -> FileChange:
    """An empty folder, its zero-byte `.keep` record added (not committed): the created event."""
    if folder_records(db, workspace_id, path):
        raise Refused(400, f'Folder "{path}" already exists')
    file_id = str(uuid.uuid4())
    try:
        storage_key = get_file_store().save(workspace_id, file_id, KEEP_FILE, b"")
    except ValueError as exc:
        raise Refused(400, str(exc))
    db.add(FileRecord(
        id=file_id,
        workspace_id=workspace_id,
        filename=f"{path}/{KEEP_FILE}",
        content_type="text/plain",
        size=0,
        storage_key=storage_key,
        uploaded_by=source,
        owner=owner,
        visibility="public",  # folders are shared structure; files carry their own
    ))
    return FileChange(type=FileChangeKind.FOLDER_CREATED, source=source, target="core", payload={"path": path})


def rename_folder(db: Session, workspace_id: str, path: str, new_path: str, *, source: str,
                  may_read: MayAct = None, may_act: MayAct = None) -> tuple:
    """Rename or move a folder by rewriting the path prefix of its contents (not
    committed): (how many records moved, the renamed event)."""
    # Moving a folder inside itself would orphan every record under it
    if new_path.startswith(f"{path}/"):
        raise Refused(400, "Cannot move a folder into itself")
    records = existing_folder(db, workspace_id, path, may_read=may_read, may_act=may_act)
    if folder_records(db, workspace_id, new_path):
        raise Refused(400, f'Folder "{new_path}" already exists')
    for record in records:
        record.filename = f"{new_path}/{record.filename[len(path) + 1:]}"
    return len(records), FileChange(
        type=FileChangeKind.FOLDER_RENAMED, source=source, target="core",
        payload={"path": path, "new_path": new_path, "count": len(records)},
    )


# ---------------------------------------------------------------------------
# A file into a folder, under its own name
# ---------------------------------------------------------------------------

def upload_target(db: Session, workspace_id: str, folder: Optional[str], name: str, on_conflict: str,
                  taken: set, *, may_read: MayAct = None, may_act: MayAct = None) -> tuple:
    """Where a file named `name` goes in `folder`: (its path, the ids of the
    records it replaces). `rename` picks the next free "(2)" name, `replace`
    soft-deletes the old record (refused, 403, unless the caller may act on
    it), `error` refuses (409, error_code "exists"). A name only files the
    caller may not read hold is neither replaced nor reported: the file gets
    the next free name, whatever `on_conflict` says."""
    target = f"{folder}/{name}" if folder else name
    replaced_ids: list = []
    if target not in taken:
        return target, replaced_ids
    olds = []
    if on_conflict == "replace" or may_read is not None:
        olds = db.execute(
            select(FileRecord)
            .where(FileRecord.workspace_id == workspace_id)
            .where(FileRecord.filename == target)
            .where(FileRecord.status == "active")
        ).scalars().all()
    unseen = may_read is not None and bool(olds) and not any(may_read(r) for r in olds)
    if on_conflict == "error" and not unseen:
        raise Refused(409, f'"{target}" already exists', {"error_code": "exists"})
    if on_conflict == "rename" or unseen:
        return next_free_name(taken, folder or "", name), replaced_ids
    _check_act(olds, may_act, "this file")
    for old in olds:
        old.status = "deleted"
        replaced_ids.append(old.id)
    return target, replaced_ids


def add_file(db: Session, workspace_id: str, file_id: str, target: str, data: bytes, content_type: str,
             storage_key: str, *, uploaded_by: str, owner: Optional[str], visibility: Optional[str],
             channel_name: Optional[str], replaced_ids: Iterable[str] = (), source_url: Optional[str] = None) -> tuple:
    """The record of a file already saved to the store (flushed, not committed): (record, uploaded event)."""
    record = FileRecord(
        id=file_id,
        workspace_id=workspace_id,
        filename=target,
        content_type=content_type,
        size=len(data),
        storage_key=storage_key,
        uploaded_by=uploaded_by,
        channel_name=channel_name,
        owner=owner,
        visibility=visibility,
    )
    db.add(record)
    db.flush()
    # Its public link (a snapshot) follows the file to the new upload.
    move_file_links(db, list(replaced_ids), file_id)
    payload = {"file_id": file_id, "filename": target, "content_type": content_type, "size": len(data)}
    if source_url:
        payload["source_url"] = source_url
    return record, FileChange(
        type=FileChangeKind.UPLOADED, source=uploaded_by,
        target=f"channel/{channel_name}" if channel_name else "core", payload=payload,
    )


async def fetch_url(url: str) -> tuple:
    """Download a direct file URL: (bytes, content type, the name its path gives).

    SSRF-safe streamed download: validates the URL (and every redirect hop)
    against internal/metadata addresses and caps the body at the upload limit
    while reading. A web page is refused: saving it as a "file" would just
    produce a broken attachment.
    """
    try:
        result = await safe_fetch(
            url,
            max_bytes=config.MAX_FILE_SIZE,
            timeout=DOWNLOAD_TIMEOUT_SECONDS,
            headers={"User-Agent": OUTBOUND_USER_AGENT},
            truncate=False,  # a file download must be complete, not truncated
        )
    except UnsafeURLError as e:
        if e.code == "RESPONSE_TOO_LARGE":
            raise Refused(400, too_large_message(), {"error_code": e.code})
        raise Refused(400, str(e), {"error_code": e.code})
    except httpx.HTTPError as e:
        raise Refused(400, f"Download failed: {e}", {"error_code": "DOWNLOAD_FAILED"})

    if result.status_code >= 400:
        raise Refused(400, f"Download failed with HTTP {result.status_code}",
                      {"error_code": "DOWNLOAD_FAILED", "status": result.status_code})
    content_type = result.content_type or "application/octet-stream"
    if content_type.startswith("text/html"):
        raise Refused(400, "URL returned a web page, not a downloadable file",
                      {"error_code": "NOT_A_FILE", "hint": "Use the page's direct image/file URL."})
    return result.content, content_type, urlparse(url).path.rsplit("/", 1)[-1] or "download"


# ---------------------------------------------------------------------------
# Moving a file
# ---------------------------------------------------------------------------

def move_file(db: Session, workspace_id: str, record: FileRecord, new_path: str, *, source: str,
              may_act: MayAct = None) -> FileChange:
    """Rename a file or move it to another folder (not committed): the updated
    event, or None when the file is there already.

    The stored bytes stay where they are; only the path changes, as a folder
    rename does. A name another file has is refused rather than overwritten.
    """
    _check_act([record], may_act, "this file")
    folder = normalize_folder_path(dirname(new_path)) if dirname(new_path) else ""
    name = sanitize_upload_name(basename(new_path))
    if folder is None or not name or basename(new_path) != name:
        raise Refused(400, "Invalid file name")
    target = f"{folder}/{name}" if folder else name
    if target == record.filename:
        return None
    if target in active_names(db, workspace_id):
        raise Refused(409, f'"{target}" already exists')
    previous = record.filename
    record.filename = target
    return FileChange(
        type=FileChangeKind.UPDATED, source=source,
        target=f"channel/{record.channel_name}" if record.channel_name else "core",
        payload={"file_id": record.id, "filename": target, "previous_filename": previous,
                 "content_type": record.content_type, "size": record.size},
    )


# ---------------------------------------------------------------------------
# Trash
#
# Deleting is soft: status flips to "deleted" and the bytes stay. A trash
# entry is one delete action — a folder is one entry however many files it
# holds — so restoring is the same gesture as deleting was. Records deleted by
# the older DELETE routes have no trash metadata; each is its own entry.
# Only purging (the web's, never a bot's) destroys anything.
# ---------------------------------------------------------------------------

def trash_key(record: FileRecord) -> str:
    """The entry a deleted record belongs to — its own id if it predates trash."""
    return record.trash_id or record.id


def trashed_records(db: Session, workspace_id: str) -> list:
    return list(db.execute(
        select(FileRecord)
        .where(FileRecord.workspace_id == workspace_id)
        .where(FileRecord.status == "deleted")
    ).scalars().all())


#: Files listed inline on a trash entry before it just reports a count.
TRASH_PREVIEW_FILES = 10


def trash_entries(records: list) -> list:
    """Group deleted records into the entries a user recognises, newest first."""
    grouped: dict = {}
    for record in records:
        grouped.setdefault(trash_key(record), []).append(record)

    entries = []
    for trash_id, group in grouped.items():
        first = group[0]
        # A folder delete tags every record with the folder it came from; a
        # file delete tags it with the file itself. Untagged (pre-trash)
        # records are single files by construction.
        path = first.trash_path or first.filename
        is_folder = len(group) > 1 or path != first.filename
        files = [f for f in group if basename(f.filename) != KEEP_FILE]
        deleted_at = max((r.deleted_at for r in group if r.deleted_at), default=None)

        entries.append({
            "trash_id": trash_id,
            "kind": "folder" if is_folder else "file",
            "path": path,
            "name": basename(path),
            "deleted_at": deleted_at.isoformat() if deleted_at else None,
            "file_count": len(files),
            "size": sum(f.size or 0 for f in files),
            "files": [
                {
                    "id": f.id,
                    "filename": f.filename,
                    "name": basename(f.filename),
                    "size": f.size,
                    "content_type": f.content_type,
                    "kind": kind_for(f.filename, f.content_type),
                }
                for f in sorted(files, key=lambda f: f.filename)[:TRASH_PREVIEW_FILES]
            ],
        })

    # Newest first; entries with no timestamp (pre-trash deletes) sort last.
    entries.sort(key=lambda e: (e["deleted_at"] is not None, e["deleted_at"] or ""), reverse=True)
    return entries


def trash(db: Session, workspace_id: str, *, file_ids: Iterable[str] = (), paths: Iterable[str] = (),
          source: str, may_read: MayAct = None, may_act: MayAct = None) -> tuple:
    """Move files and folders to the trash (not committed): (entries, not_found, events).

    Anything already gone, or that the caller may not read, is reported in
    `not_found` rather than refused — a stale list on the client shouldn't
    block deleting the rest. One the caller may not act on refuses the whole
    request (Refused, 403) before anything changes.
    """
    now = datetime.now(timezone.utc)
    entries: list = []
    not_found: list = []
    events: list = []
    planned: list = []   # (records, path, kind, event)
    claimed: set = set()  # ids already in a planned entry

    def _trash(records: list, path: str, kind: str) -> None:
        trash_id = str(uuid.uuid4())
        for record in records:
            record.status = "deleted"
            record.deleted_at = now
            record.trash_id = trash_id
            record.trash_path = path
        revoke_file_links(db, [r.id for r in records])
        counted = [r for r in records if basename(r.filename) != KEEP_FILE]
        entries.append({
            "trash_id": trash_id,
            "kind": kind,
            "path": path,
            "name": basename(path),
            "file_count": len(counted),
            "size": sum(r.size or 0 for r in counted),
        })

    for file_id in file_ids or []:
        record = db.execute(
            select(FileRecord)
            .where(FileRecord.id == file_id)
            .where(FileRecord.workspace_id == workspace_id)
            .where(FileRecord.status == "active")
        ).scalar_one_or_none()
        if not record or record.id in claimed or (may_read is not None and not may_read(record)):
            not_found.append(file_id)
            continue
        _check_act([record], may_act, "this file")
        claimed.add(record.id)
        planned.append(([record], record.filename, "file", FileChange(
            type=FileChangeKind.DELETED, source=source, target="core",
            payload={"file_id": record.id, "filename": record.filename},
        )))

    for raw_path in paths or []:
        folder = normalize_folder_path(raw_path)
        if not folder:
            not_found.append(raw_path)
            continue
        try:
            records = existing_folder(db, workspace_id, folder, may_read=may_read, may_act=may_act)
        except Refused as r:
            if r.status != 404:
                raise
            not_found.append(raw_path)
            continue
        # A file (or folder) named earlier in the same request goes as that entry.
        records = [r for r in records if r.id not in claimed]
        if not records:
            not_found.append(raw_path)
            continue
        claimed.update(r.id for r in records)
        planned.append((records, folder, "folder", FileChange(
            type=FileChangeKind.FOLDER_DELETED, source=source, target="core",
            payload={"path": folder, "count": len(records)},
        )))

    # Every check passed before anything changes: a refusal leaves it all as it was.
    for records, path, kind, event in planned:
        _trash(records, path, kind)
        events.append(event)

    return entries, not_found, events


def trash_selection(db: Session, workspace_id: str, trash_ids: Optional[Iterable[str]], *,
                    may_read: MayAct = None, may_act: MayAct = None) -> tuple:
    """The trash entries a restore or purge names (None: all of them), record
    by record: ({trash_id: its records}, the asked-for ids not found).

    An entry none of whose records the caller may read is not found, as if it
    were not there (with None, it is simply left out). Refused (403) when the
    caller may not act on a record of an entry it names, seen or not: an
    entry, like the folder it may be, changes whole or not at all.
    """
    wanted = None if trash_ids is None else set(trash_ids)
    grouped: dict = {}
    for record in trashed_records(db, workspace_id):
        if wanted is None or trash_key(record) in wanted:
            grouped.setdefault(trash_key(record), []).append(record)
    if may_read is not None:
        grouped = {k: g for k, g in grouped.items() if any(may_read(r) for r in g)}
    _check_act([r for g in grouped.values() for r in g], may_act,
               "this trash entry" if len(grouped) == 1 else "these trash entries")
    return grouped, sorted((wanted or set()) - set(grouped))


def restore(db: Session, workspace_id: str, *, trash_ids: Optional[Iterable[str]], source: str,
            may_read: MayAct = None, may_act: MayAct = None) -> tuple:
    """Put trash entries back where they were (None: all of them; not committed):
    (entries, not_found, events). Who may: trash_selection.

    If something has taken the name in the meantime, the restored file lands
    beside it as "report (2).pdf" rather than overwriting or failing — the
    trash's job is to give things back, not to adjudicate names.
    """
    grouped, not_found = trash_selection(db, workspace_id, trash_ids, may_read=may_read, may_act=may_act)
    if not grouped:
        return [], not_found, []

    taken = active_names(db, workspace_id)

    entries = []
    for trash_id, group in grouped.items():
        renamed = 0
        for record in group:
            target = record.filename
            if target in taken:
                target = next_free_name(taken, dirname(record.filename), basename(record.filename))
                renamed += 1
            record.filename = target
            record.status = "active"
            record.deleted_at = None
            record.trash_id = None
            record.trash_path = None
            taken.add(target)

        counted = [r for r in group if basename(r.filename) != KEEP_FILE]
        entries.append({
            "trash_id": trash_id,
            "file_count": len(counted),
            "renamed_count": renamed,
            "files": [{"id": r.id, "filename": r.filename} for r in counted],
        })

    events = [FileChange(type=FileChangeKind.RESTORED, source=source, target="core",
                    payload={"trash_id": e["trash_id"], "count": e["file_count"]}) for e in entries]
    return entries, not_found, events
