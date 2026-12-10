"""Files writes: uploading, organising, replacing a file's content and changing who sees it.

The write decisions are made here: where an upload lands and under which name,
who owns it and who sees it, which records a change may touch, the refusal
order, the whole-folder and whole-entry refusals, the `.keep` exemption, and
each commit point. The adapters stage the record writes (FileRecords), store
and drop content (FileContent), move or revoke public links (FileLinks, the
Files to Sharing bridge), place a bare name (FilePlacement), commit an
assistant note's upload (UploadNotes) and download a URL (FileDownloads).

An operation that stages its file event asks FileEvents with the request's
credential, which the FileWriter carries, and commits only when the event was
staged. Every other operation commits its state and returns its events;
Boundary records each after that commit.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import mimetypes
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

from app.business.conversations import UnitOfWork
from app.business.file_types import kind_for
from app.business.files import (
    KEEP_FILE, AgentReader, BotReader, FileAccess, FileContent, FileReader, FileRejected, Files, HeldReader,
    MachineReader, PersonReader, RequestCredential, StoredFile, basename, dirname, normalize_folder_path, too_large_message, trash_key,
)
from app.business.owned_changes import FileChange, FileChangeKind
from app.business.room_names import normalize_visibility

logger = logging.getLogger(__name__)

CONFLICT_MODES = ("rename", "replace", "error")
#: Where a bare name goes when no folder is found for it.
UPLOADED_FILES = "uploaded_files"

Check = Callable[[StoredFile], bool] | None


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

def sanitize_upload_name(raw: str) -> str | None:
    """A safe leaf name, or None if there isn't one.

    Browsers send bare names, but a client can send anything: the folder comes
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
        # A dotfile like ".env" has no stem: suffix the whole name instead of
        # producing " (2).env".
        stem, dot, ext = name, "", ""
    suffix = f".{ext}" if dot else ""

    counter = 2
    while True:
        candidate = full(f"{stem} ({counter}){suffix}")
        if candidate not in taken:
            return candidate
        counter += 1


def owner_for(reader: FileReader, source: str | None) -> str | None:
    """Who owns a new record: the signed-in person, the identified agent, else the caller's `source`."""
    if isinstance(reader, PersonReader) and reader.email:
        return f"human:{reader.email}"
    if isinstance(reader, AgentReader):
        return f"openagents:{reader.agent_name}"
    return (source or "").strip() or None


def default_visibility(reader: FileReader, room: str | None, requested: str | None) -> str | None:
    """Who sees a new record: the requested private or public; a machine credential's
    upload is public; otherwise private, or the room's people (None) in a room."""
    if requested == "inherit" and room:
        return None
    visibility = normalize_visibility(requested)
    if visibility in ("private", "public"):
        return visibility
    if isinstance(reader, MachineReader):
        return "public"
    return None if room else "private"


def label_of(reader: FileReader) -> str:
    """The caller as an event source names it."""
    if isinstance(reader, AgentReader):
        return f"openagents:{reader.agent_name}"
    if isinstance(reader, PersonReader) and reader.email:
        return f"human:{reader.email}"
    return "machine" if isinstance(reader, MachineReader) else "anonymous"


def folder_rename_changes_nothing(path: str, new_path: str) -> bool:
    """Whether renaming the folder `path` to `new_path` changes nothing (the same path). Refused
    as "invalid" when `new_path` is inside `path`: the move would orphan every record under it.
    Both checks need no Workspace, so a request makes them before it resolves one."""
    if path == new_path:
        return True
    if new_path.startswith(f"{path}/"):
        raise FileRejected("invalid", "Cannot move a folder into itself")
    return False


def _target(record: StoredFile) -> str:
    return f"channel/{record.channel_name}" if record.channel_name else "core"


def _change(kind: FileChangeKind, source: str, payload: dict, target: str = "core") -> FileChange:
    return FileChange(type=kind, source=source, target=target, payload=payload)


# ---------------------------------------------------------------------------
# Requests and results
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FileWriter:
    """The caller of a write: its reader, the credentials its request presented (FileEvents
    and FileAccess.credential_holds read them) and the `source` the request names (None when
    it names none)."""

    reader: FileReader
    credential: RequestCredential
    source: str | None = None

    @property
    def label(self) -> str:
        """The event source of a REST change: the named source, else "human:user"."""
        return self.source or "human:user"


@dataclass(frozen=True)
class NewFile:
    id: str
    filename: str
    content_type: str | None
    size: int
    storage_key: str
    uploaded_by: str | None
    owner: str | None
    visibility: str | None
    channel_name: str | None


@dataclass(frozen=True)
class SentBytes:
    """An upload's bytes, sent under `name`."""

    name: str
    data: bytes
    content_type: str | None


@dataclass(frozen=True)
class SentUrl:
    """A URL to download an upload's bytes from, and the name to give them (else the URL's)."""

    url: str
    name: str | None = None


#: SingleUpload.owner_source: the owner rule reads the uploader an assistant note leaves.
UPLOADER = object()


@dataclass(frozen=True)
class SingleUpload:
    """One file sent over HTTP: its bytes, or a URL to download them from.

    `uploader` is the source the upload names. The owner rule reads `owner_source`, or, when
    it is UPLOADER, the uploader as an assistant note leaves it (the note's bot in a note's room).
    """

    content: SentBytes | SentUrl
    room: str | None
    dm_with: str | None
    visibility: str | None
    uploader: str
    owner_source: object = None


@dataclass
class Uploaded:
    """A saved upload. `filename`, `content_type` and `size` are the upload's own, as it was
    saved: a later change to the record does not change them."""

    record: StoredFile
    reader: HeldReader
    uploaded_by: str
    room: str | None
    note: object | None
    filename: str
    content_type: str | None
    size: int


class IncomingFile(Protocol):
    filename: str | None
    content_type: str | None

    async def read(self) -> bytes: ...


@dataclass(frozen=True)
class FileFacts:
    """A record's fields as the operation read them, before its commit."""

    id: str
    filename: str
    content_type: str | None
    size: int | None
    uploaded_by: str | None
    channel_name: str | None
    status: str
    created_at: datetime | None

    @classmethod
    def of(cls, record: StoredFile) -> FileFacts:
        return cls(record.id, record.filename, record.content_type, record.size, record.uploaded_by,
                   record.channel_name, record.status, record.created_at)


@dataclass
class BatchFile:
    record: FileFacts
    name: str
    replaced: bool
    metadata: dict


@dataclass
class BatchUpload:
    files: list[BatchFile]
    skipped: list[dict]
    changes: list[FileChange]


@dataclass
class Purged:
    purged: int
    entries: int
    storage_errors: int
    not_found: list
    change: FileChange | None


@dataclass
class Moved:
    record: StoredFile
    previous: str
    reader: HeldReader
    change: FileChange | None


@dataclass
class Replaced:
    record: StoredFile
    sha256: str
    reader: HeldReader
    change: FileChange


@dataclass(frozen=True)
class BotWake:
    """Where the bot was woken: the room (None for a one-to-one chat) and the sender's address."""

    room: str | None
    sender: str


@dataclass(frozen=True)
class BotUpload:
    folder: str
    create_folder: bool
    name: str | None
    text: str | None
    base64: str | None
    url: str | None
    content_type: str | None
    visibility: str | None


@dataclass
class BotUploaded:
    record: StoredFile
    target: str
    leaf: str
    content_type: str
    visibility: str | None
    changes: list[FileChange]


@dataclass(frozen=True)
class BotChange:
    action: str | None
    path: str
    file_id: str | None
    to: str
    create_folder: bool
    trash_id: str


@dataclass(frozen=True)
class FolderMade:
    path: str
    changes: list[FileChange]


@dataclass(frozen=True)
class EntryRestored:
    entry: dict
    changes: list[FileChange]


@dataclass(frozen=True)
class EntryTrashed:
    entry: dict
    changes: list[FileChange]


@dataclass(frozen=True)
class FileInPlace:
    """The file is at the new path already: nothing changed."""

    path: str
    changes: list[FileChange] = field(default_factory=list)


@dataclass(frozen=True)
class FileMoved:
    path: str
    previous: str
    changes: list[FileChange]


@dataclass(frozen=True)
class FolderInPlace:
    """The folder is at the new path already: nothing changed."""

    path: str
    changes: list[FileChange] = field(default_factory=list)


@dataclass(frozen=True)
class FolderMoved:
    path: str
    previous: str
    count: int
    changes: list[FileChange]


#: What a bot's change did, for its answer: one case per outcome, each with its own facts.
BotChanged = FolderMade | EntryRestored | EntryTrashed | FileInPlace | FileMoved | FolderInPlace | FolderMoved


class NoFileWrites(FileRejected):
    """A bot that may not change Files at all: it has no owner, or its owner left the team."""

    def __init__(self, message: str):
        super().__init__("forbidden", message)


# ---------------------------------------------------------------------------
# Driven ports
# ---------------------------------------------------------------------------

class FileRecords(Files, Protocol):
    """The scope's Workspace file records, for a change in the operation's unit of work."""

    def workspace_id(self) -> str:
        """Names the Workspace of the operation's scope, as `Files.workspace_id` does."""

    # [DRIVEN-PORT]: FileRecords.in_folder(path)
    def in_folder(self, path: str) -> list[StoredFile]:
        """Concept: the file records a Files write changes.
        Contract: returns every active record inside `path`, at any depth.
        """

    # [DRIVEN-PORT]: FileRecords.at(path)
    def at(self, path: str) -> list[StoredFile]:
        """Concept: the file records a Files write changes.
        Contract: returns every active record at exactly `path`.
        Not guaranteed: that a path stays free after the read: two operations can take one path.
        """

    # [DRIVEN-PORT]: FileRecords.active_names()
    def active_names(self) -> set[str]:
        """Concept: the file records a Files write changes.
        Contract: returns the paths of the Workspace's active file records.
        Not guaranteed: that a path stays free after the read: two operations can take one path.
        """

    # [DRIVEN-PORT]: FileRecords.add(file, *, flush)
    def add(self, file: NewFile, *, flush: bool) -> StoredFile:
        """Concept: the file records a Files write changes.
        Contract: stages a new record in the operation's unit of work; with `flush`, writes it at once so
        links can name it.
        """

    # [DRIVEN-PORT]: FileRecords.save(file)
    def save(self, file: StoredFile) -> None:
        """Concept: the file records a Files write changes.
        Contract: stages the changes made to a record the operation loaded, in its unit of work.
        """

    # [DRIVEN-PORT]: FileRecords.remove(file)
    def remove(self, file: StoredFile) -> None:
        """Concept: the file records a Files write changes.
        Contract: stages the record's deletion for good, in the operation's unit of work.
        """

    # [DRIVEN-PORT]: FileRecords.replace_content(file, old_key, new_key, size)
    def replace_content(self, file: StoredFile, old_key: str, new_key: str, size: int) -> bool:
        """Concept: the file records a Files write changes.
        Contract: points the record at new content, with its size, only while it is active, still holds
        `old_key` and keeps its name: whether it did. The file keeps its id and links.
        """

    # [DRIVEN-PORT]: FileRecords.make_public(file)
    def make_public(self, file: StoredFile) -> None:
        """Concept: the file records a Files write changes.
        Contract: stages the file's visibility as public, in the caller's unit of work (Issues' publish of
        an attached file).
        """


class FileLinks(Protocol):
    """The Files to Sharing bridge: public links follow a file's changes in the same unit of work."""

    # [DRIVEN-PORT]: FileLinks.revoke(file_ids)
    def revoke(self, file_ids: Sequence[str]) -> None:
        """Concept: the public links of files.
        Contract: stages the revocation of every public link of the files, in the Files write's unit of
        work. The adapter calls Sharing's `PublicLinkStaging.stage_revocation`.
        Not guaranteed: that a link's viewer stops seeing the file before the commit.
        """

    # [DRIVEN-PORT]: FileLinks.move(old_ids, new_id)
    def move(self, old_ids: Sequence[str], new_id: str) -> None:
        """Concept: the public links of files.
        Contract: a file replaced by a new upload at its path keeps its public link: it stages pointing the
        newest unrevoked public link of the replaced files at the new file and the revocation of their
        other public links. The adapter calls Sharing's `PublicLinkStaging.stage_file_relocation`.
        Not guaranteed: that a link's viewer stops seeing the file before the commit.
        """


class FilePlacement(Protocol):
    # [DRIVEN-PORT]: FilePlacement.folder(reader, room, dm_with)
    def folder(self, reader: FileReader, room: str | None, dm_with: str | None) -> str | None:
        """Concept: where a bare file name goes.
        Contract: returns where a file sent with a bare name goes: the room's folder, the one-to-one
        chat's, else the sender's own; a bot's, the person who asked it. None when there is none.
        """

    # [DRIVEN-PORT]: FilePlacement.free_path(folder, name)
    def free_path(self, folder: str, name: str) -> str:
        """Concept: where a bare file name goes.
        Contract: returns `folder/name`, or the next free "(2)" name when that is taken.
        Not guaranteed: that a free path stays free after the read.
        """


class UploadNotes(Protocol):
    """An assistant note's private room, which an upload into it is kept in."""

    # [DRIVEN-PORT]: UploadNotes.is_note_room(room)
    def is_note_room(self, room: str | None) -> bool:
        """Concept: an upload into an assistant note's private room.
        Contract: says whether a room name is an assistant note's room.
        """

    # [DRIVEN-PORT]: UploadNotes.room(room, agent_name)
    def room(self, room: str | None, agent_name: str | None):
        """Concept: an upload into an assistant note's private room.
        Contract: returns the note whose room `room` is, or None for an ordinary room. FileRejected "gone"
        when it is a note room that no longer exists or is another agent's, and "unavailable" when the note
        store cannot be reached.
        """

    # [DRIVEN-PORT]: UploadNotes.owner(room)
    def owner(self, room: str) -> str | None:
        """Concept: an upload into an assistant note's private room.
        Contract: returns the person a note room belongs to, when the note can be found; None otherwise.
        """

    # [DRIVEN-PORT]: UploadNotes.commit(note, storage_key)
    async def commit(self, note, storage_key: str) -> None:
        """Concept: an upload into an assistant note's private room.
        Contract: checks the note again under its lock, then commits the upload. FileRejected "gone", with
        the upload rolled back and its content dropped, when the note is gone.
        Not guaranteed: that a note outlives its commit.
        """


class FileDownloads(Protocol):
    # [DRIVEN-PORT]: FileDownloads.fetch(url)
    async def fetch(self, url: str) -> tuple[bytes, str, str]:
        """Concept: a file downloaded from a URL for an upload.
        Contract: returns a direct file URL's (bytes, content type, the name its path gives), or
        FileRejected "invalid" with its error_code: for an unsafe address on any redirect, a body over the
        size limit, a failed request, an HTTP error answer and a web page. It runs before any database
        write of the operation.
        Not guaranteed: a download that the source answers the same the next time.
        """


class FileEvents(Protocol):
    # [DRIVEN-PORT]: FileEvents.stage(credential, change)
    def stage(self, credential: RequestCredential, change: FileChange) -> bool:
        """Concept: the event of an upload or of a one-file delete.
        Contract: stages the change's event in the operation's unit of work when the event credential
        allows it: whether it did. The event credential is the request's Workspace token, else the shared
        Workspace credential as the Workspace holds it now.
        Not guaranteed: a staged event's delivery to a live subscriber.
        """


# ---------------------------------------------------------------------------
# Driving port
# ---------------------------------------------------------------------------

class FileWritesPort(Protocol):
    """The Files writes. Every write acts on the file record the request found first, as that request
    loaded it, in the Workspace the request resolved. Each REST write except make_folder holds the
    caller's reader once and asks every access fact about a file record with that held reader; move_file
    also asks whether the request's credentials hold the member role. bot_upload and bot_change take the
    bot's name and its owner's email instead of a FileWriter; they first check that the owner is still in
    the Workspace, in any role, before any other check or write, and a shared bot does not use the access
    it inherits from its owner.
    A new file record is owned by the signed-in person, else the identified agent, else the request's
    `source`. It is private, or in a room has no visibility of its own and follows the room's people; from
    a machine credential it is public. A request that asks for private or public gets it, and "inherit"
    in a room gets the room's people; a bot's upload that asks for private or public is not attached to
    the room. An upload into an assistant note's room is private. A folder's `.keep` record is public and
    never refuses a folder change.
    A write that records events commits its change first and returns the events; Boundary then records
    each, in order, with its own commit. When a record fails after the change committed, the request
    answers an error although the change is saved; in a batch, a failed record stops the later ones.
    """

    # [DRIVING-PORT]: FileWritesPort.upload_file(writer, upload)
    async def upload_file(self, writer: FileWriter, upload: SingleUpload) -> Uploaded:
        """Use case: F1.1.
        Concept: one file uploaded over HTTP (multipart, base64 or a URL).
        Contract: stores the content, then saves the file's record into the folder its name or the chat
        gives: a name with a "/" as given, else a bare name into the folder FilePlacement gives for the
        caller, the room and the one-to-one chat (or "uploaded_files"), under a free name. It checks an
        assistant note's room first ("gone" 410 for a note that is gone, "unavailable" 503 for an
        unreachable note store); a URL upload then downloads the content, before any database write. An
        upload carries bytes with a name, or a URL with an optional name, never both. An assistant note's
        room keeps the upload private to the note, owned by the note's bot, and commits it through the
        note, which checks the note again under its lock and drops the content when it is gone, with no
        event. Otherwise the upload event is staged and the upload commits only when the event credential
        allowed it; when it did not, the request answers success, nothing is saved and the stored content
        stays. It returns the name, media type and byte count it saved.
        Not guaranteed: one change across the record and the content store.
        """

    # [DRIVING-PORT]: FileWritesPort.upload_files(writer, folder, incoming, on_conflict, room, visibility)
    async def upload_files(self, writer: FileWriter, folder: str | None, incoming: Sequence[IncomingFile],
                           on_conflict: str, room: str | None, visibility: str | None) -> BatchUpload:
        """Use case: F1.2.
        Concept: several files uploaded into one folder.
        Contract: saves the files into one folder, under their own names, each on its own: a bad one is
        skipped with its reason while the rest land. A taken name gets the next free "(2)" name; with
        "replace" the old record is deleted (only when the caller may change it) and its public links move
        to the new file; with "error" the name is refused. A name held only by records the caller may not
        read gets the next free name whatever the mode. One commit for the whole batch; Boundary then records
        one event per file, in order.
        """

    # [DRIVING-PORT]: FileWritesPort.make_folder(writer, path)
    def make_folder(self, writer: FileWriter, path: str) -> FileChange:
        """Use case: F1.3.
        Concept: an empty folder.
        Contract: saves the folder's zero-byte, public `.keep` record and commits. It asks no access fact.
        It stores the content holding the event loop until the store answers, so no other request on that
        loop runs between its free-name check and its record write (bot_upload and bot_change's folder do
        the same; upload_file and upload_files do not). It returns the change,
        which Boundary then records as an event.
        """

    # [DRIVING-PORT]: FileWritesPort.rename_folder(writer, path, new_path)
    def rename_folder(self, writer: FileWriter, path: str, new_path: str) -> tuple[int, FileChange | None]:
        """Use case: F1.3.
        Concept: renaming or moving a folder.
        Contract: rewrites the path prefix of the folder's records and commits; Boundary then records the
        change. It returns the count of records moved with the change. A rename to the same path changes
        nothing and commits nothing: (0, None), decided before the Workspace is resolved, as is the refusal
        of a move into itself ("invalid"). It then refuses a folder with no record the caller may read
        ("missing"), the whole change when the caller may not act on one of its records, read or not
        ("forbidden"), and a destination where a folder is ("invalid").
        """

    # [DRIVING-PORT]: FileWritesPort.delete_folder(writer, path)
    def delete_folder(self, writer: FileWriter, path: str) -> tuple[int, FileChange]:
        """Use case: F1.3.
        Concept: the legacy folder delete.
        Contract: marks every record of the folder deleted with no trash metadata, stages the revocation of
        their public links and commits; Boundary then records the change. It returns the count with the
        change. It refuses as `rename_folder` does for a folder the caller may not read or act on.
        """

    # [DRIVING-PORT]: FileWritesPort.move_file(writer, file, path)
    def move_file(self, writer: FileWriter, file: StoredFile, path: str) -> Moved:
        """Use case: F1.3.
        Concept: renaming one file or moving it into an existing folder.
        Contract: renames one file or moves it into an existing folder (found whatever its letter case). It
        refuses, in order: a folder's `.keep` record ("missing", before the Workspace is resolved); a file
        the caller may not read ("missing"); a caller whose request credential does not hold the member
        role ("forbidden"); a new path with no file name ("invalid"); a folder that does not exist
        ("missing"); a new path where a folder is ("conflict"); a caller without the act right
        ("forbidden"); and a new path another file has ("conflict"). A refused move rolls back; a move to
        where the file is commits nothing. Otherwise it commits, then Boundary records.
        """

    # [DRIVING-PORT]: FileWritesPort.trash(writer, file_ids, paths)
    def trash(self, writer: FileWriter, file_ids: Sequence[str], paths: Sequence[str]) -> tuple:
        """Use case: F1.3.
        Concept: moving files and folders to the trash.
        Contract: moves the named files and folders to the trash, by the caller's read and act rights, and
        commits, staging the revocation of their public links; Boundary then records one event per entry.
        A name that is gone or unreadable goes in the not-found list; the whole request is refused before
        any change when the caller may not act on one of them. It returns the entries, the names not found and
        the changes.
        """

    # [DRIVING-PORT]: FileWritesPort.restore(writer, trash_ids)
    def restore(self, writer: FileWriter, trash_ids: Sequence[str] | None) -> tuple:
        """Use case: F1.3.
        Concept: restoring trash entries.
        Contract: restores the named trash entries, or all of them when none is named. It commits only when
        an entry was restored; Boundary then records one event per entry. An entry none of whose records
        the caller may read is left out; the whole request is refused when the caller may not act on one
        record of a named entry. purge leaves out and refuses entries the same way.
        """

    # [DRIVING-PORT]: FileWritesPort.purge(writer, trash_ids)
    async def purge(self, writer: FileWriter, trash_ids: Sequence[str] | None) -> Purged:
        """Use case: F1.3.
        Concept: deleting trash entries for good.
        Contract: deletes the named trash entries for good, or all of them when none is named. Each
        record's content is dropped before the commit, a failed drop only counted; the records are then
        deleted and committed together, and Boundary records one purge event when there was any record.
        Not guaranteed: that every record's content was dropped.
        """

    # [DRIVING-PORT]: FileWritesPort.delete_file(writer, file)
    def delete_file(self, writer: FileWriter, file: StoredFile) -> None:
        """Use case: F1.3.
        Concept: the legacy one-file delete.
        Contract: marks the file deleted with no trash metadata, stages the revocation of its public links
        and stages its event with the source "human:user". It commits only when the event was staged. It
        refuses a file the caller may not read ("missing") or may not act on ("forbidden").
        """

    # [DRIVING-PORT]: FileWritesPort.replace_file(writer, file, text, base_sha256)
    async def replace_file(self, writer: FileWriter, file: StoredFile, text: str, base_sha256: str | None) -> Replaced:
        """Use case: F1.4.
        Concept: a markdown file's new text.
        Contract: saves the new text under a fresh content key and commits. It is refused when the text
        the editor opened (`base_sha256`) is not the stored one, and when the file changed while the new
        content was stored: that content is dropped. After the commit the old content is dropped; Boundary
        then records the update; a failed drop does not fail the edit. It refuses, in order, a file the
        caller may not read ("missing"), a file that is not markdown ("invalid"), a caller who may not act
        on it ("forbidden"), content over the size limit ("invalid") and a `base_sha256` that is not the
        stored content's hash ("conflict").
        """

    # [DRIVING-PORT]: FileWritesPort.set_file_visibility(writer, file, visibility)
    def set_file_visibility(self, writer: FileWriter, file: StoredFile, visibility: str | None) -> HeldReader:
        """Use case: F1.5.
        Concept: who sees a file: private, public, or (a room's file only) its room's people.
        Contract: sets the file's visibility and commits, even when nothing changed, with no file event and
        no public link revoked. It returns the held reader. Only who may manage the file may change it
        ("forbidden"): not found when the caller cannot read it either ("missing"); the visibility value is
        checked after those.
        """

    def bot_may_write(self, owner_email: str | None) -> None:
        """A bot changes Files only while it has an owner who is still in the team (any role); it raises
        NoFileWrites otherwise.
        """

    # [DRIVING-PORT]: FileWritesPort.bot_upload(agent_name, owner_email, wake, upload)
    async def bot_upload(self, agent_name: str, owner_email: str | None, wake: BotWake, upload: BotUpload) -> BotUploaded:
        """Use case: F1.1.
        Concept: a bot saving a file into Files (workspace_upload_file).
        Contract: saves text, base64 or a URL's content into a folder, always under a free name. The
        default folder is where a file sent in the wake's chat goes. An assistant note's room keeps the
        file private and commits it through the note with no event; otherwise the upload commits and
        Boundary records its event. A refusal rolls back. It refuses a bot with no owner still in the team
        (NoFileWrites).
        """

    # [DRIVING-PORT]: FileWritesPort.bot_change(agent_name, owner_email, change)
    async def bot_change(self, agent_name: str, owner_email: str | None, change: BotChange) -> BotChanged:
        """Use case: F1.3.
        Concept: a bot organising files (workspace_manage_files).
        Contract: makes a folder, moves, trashes or restores, never purges. The bot's rights decide,
        without its owner's when other people may call it. Restore needs every record of the entry
        readable. Each change commits, then Boundary records its events; a refusal rolls back. It refuses a
        bot with no owner still in the team (NoFileWrites).
        """


class FileWrites:
    def __init__(self, work: UnitOfWork, files: FileRecords, content: FileContent, access: FileAccess,
                 links: FileLinks, placement: FilePlacement, notes: UploadNotes, downloads: FileDownloads,
                 events: FileEvents, max_size: Callable[[], int], bot_reader: Callable[[str, str | None], BotReader]):
        self.work = work
        self.files = files
        self.content = content
        self.access = access
        self.links = links
        self.placement = placement
        self.notes = notes
        self.downloads = downloads
        self.events = events
        self.max_size = max_size
        self.bot_reader = bot_reader

    # -- commit points ----------------------------------------------------------

    def _commit(self) -> None:
        self.work.write()
        self.work.commit()

    # -- rights -----------------------------------------------------------------

    def _readable(self, held) -> Check:
        return lambda record: self.access.readable(held, record)

    def _actable(self, held) -> Check:
        return lambda record: self.access.right(held, record, "act").allowed

    def _bot_may(self, bot: BotReader, right: str) -> Check:
        def may(record):
            # A shared bot cannot use the access it inherits from its owner.
            fact = self.access.right(bot.reader, record, right)
            return fact.allowed and not (bot.shared and fact.inherited_from_owner)
        return may

    @staticmethod
    def _check_act(records: Iterable[StoredFile], act: Check, what: str) -> None:
        """Refused when the caller may not act on one of `records`. A `.keep` is the folder
        itself, shared structure with no content (a made folder's `.keep` is public): one a
        person wrote by hand as private must not lock the folder."""
        if act is None:
            return
        blocked = sum(1 for r in records if basename(r.filename) != KEEP_FILE and not act(r))
        if blocked:
            raise FileRejected("forbidden", f"You cannot change {blocked} of the files in {what}"
                               if what != "this file" else "No access to this file", {"error_code": "no_access"})

    def _existing_folder(self, path: str, read: Check, act: Check) -> list[StoredFile]:
        """Every active record in the folder `path`, for a change to all of them.

        Not found when there is none the caller may read, as if the folder were not
        there; refused when there is one, seen or not, the caller may not act on: a
        folder changes whole or not at all.
        """
        records = self.files.in_folder(path)
        if not records or (read is not None and not any(read(r) for r in records)):
            raise FileRejected("missing", f'Folder "{path}" not found')
        self._check_act(records, act, "this folder")
        return records

    # -- uploads ----------------------------------------------------------------

    def _place(self, folder: str | None, name: str, on_conflict: str, taken: set, read: Check,
               act: Check) -> tuple[str, list[str]]:
        """Where a file named `name` goes in `folder`: (its path, the ids of the records it
        replaces). "rename" takes the next free "(2)" name, "replace" deletes the old record
        (refused unless the caller may act on it), "error" refuses. A name only files the
        caller may not read hold is neither replaced nor reported: the file gets the next
        free name, whatever `on_conflict` says."""
        target = f"{folder}/{name}" if folder else name
        replaced: list[str] = []
        if target not in taken:
            return target, replaced
        olds = []
        if on_conflict == "replace" or read is not None:
            olds = self.files.at(target)
        unseen = read is not None and bool(olds) and not any(read(r) for r in olds)
        if on_conflict == "error" and not unseen:
            raise FileRejected("conflict", f'"{target}" already exists', {"error_code": "exists"})
        if on_conflict == "rename" or unseen:
            return next_free_name(taken, folder or "", name), replaced
        self._check_act(olds, act, "this file")
        for old in olds:
            old.status = "deleted"
            self.files.save(old)
            replaced.append(old.id)
        return target, replaced

    async def _store(self, file_id: str, name: str, data: bytes) -> str:
        """Store without holding the event loop: another request may run during the wait."""
        try:
            return await self.content.store(self.files.workspace_id(), file_id, name, data)
        except ValueError as exc:
            raise FileRejected("invalid", str(exc)) from exc

    def _store_now(self, file_id: str, name: str, data: bytes) -> str:
        """Store holding the event loop, so no other request takes the name between the
        operation's free-name check and its record write."""
        try:
            return self.content.store_now(self.files.workspace_id(), file_id, name, data)
        except ValueError as exc:
            raise FileRejected("invalid", str(exc)) from exc

    def _add(self, file_id: str, target: str, data: bytes, content_type: str | None, storage_key: str, *,
             uploaded_by: str, owner: str | None, visibility: str | None, room: str | None,
             replaced: Sequence[str] = (), source_url: str | None = None) -> tuple[StoredFile, FileChange]:
        """The record of content already stored, written at once, and its upload event."""
        record = self.files.add(NewFile(file_id, target, content_type, len(data), storage_key, uploaded_by, owner,
                                        visibility, room), flush=True)
        self.links.move(list(replaced), file_id)
        payload = {"file_id": file_id, "filename": target, "content_type": content_type, "size": len(data)}
        if source_url:
            payload["source_url"] = source_url
        return record, _change(FileChangeKind.UPLOADED, uploaded_by, payload,
                               f"channel/{room}" if room else "core")

    async def upload_file(self, writer, upload):
        """One file over HTTP (multipart, base64 or a URL), into the folder its name or the chat gives.

        An assistant note's room keeps the upload private to the note, owned by the note's bot,
        and commits it through the note with no event. Otherwise the upload event is staged
        and the upload commits only when the event credential allowed it; when it did not,
        nothing is saved and the stored content stays.
        """
        reader = writer.reader
        note = self.notes.room(upload.room, getattr(reader, "agent_name", None))
        if note is not None:
            room, uploaded_by, dm_with = None, f"openagents:{note.bot}", f"human:{note.owner}"
        else:
            room, uploaded_by, dm_with = upload.room, upload.uploader, upload.dm_with
        sent = upload.content
        if isinstance(sent, SentUrl):
            # Preparation: the download is an outside wait before any write.
            data, content_type, url_name = await self.downloads.fetch(sent.url)
            name = sent.name or url_name
        else:
            data, content_type, name = sent.data, sent.content_type, sent.name
        folder = self.placement.folder(reader, room, dm_with)
        if "/" in name:
            filename = name
        else:
            filename = self.placement.free_path(folder or UPLOADED_FILES, sanitize_upload_name(name) or "file")
        file_id = str(uuid.uuid4())
        storage_key = await self._store(file_id, basename(filename), data)
        held = self.access.hold(reader)
        record = self.files.add(NewFile(
            file_id, filename, content_type, len(data), storage_key, uploaded_by,
            owner_for(reader, uploaded_by if upload.owner_source is UPLOADER else upload.owner_source),
            "private" if note is not None else default_visibility(reader, room, upload.visibility), room,
        ), flush=False)
        payload = {"file_id": file_id, "filename": filename, "content_type": content_type, "size": len(data)}
        if isinstance(sent, SentUrl):
            payload["source_url"] = sent.url
        change = _change(FileChangeKind.UPLOADED, uploaded_by, payload, f"channel/{room}" if room else "core")
        if note is not None:
            await self.notes.commit(note, storage_key)
        elif self.events.stage(writer.credential, change):
            self._commit()
        return Uploaded(record, held, uploaded_by, room, note, filename, content_type, len(data))

    async def upload_files(self, writer, folder, incoming, on_conflict, room, visibility):
        """Files into one folder, under their own names, each on its own: a bad one is skipped
        with its reason while the rest land. One commit for the whole batch; Boundary then
        records one event per file, in order."""
        reader = writer.reader
        uploaded_by = writer.label
        held = self.access.hold(reader)
        owner = owner_for(reader, uploaded_by)
        chosen = default_visibility(reader, room, visibility)
        read, act = self._readable(held), self._actable(held)
        # Names in use, plus the ones this request hands out: two files named
        # report.pdf in one drop must not both become report.pdf.
        taken = self.files.active_names()
        files: list[BatchFile] = []
        skipped: list[dict] = []
        changes: list[FileChange] = []
        for upload in incoming:
            name = sanitize_upload_name(upload.filename or "")
            if not name:
                skipped.append({"filename": upload.filename, "reason": "invalid_name"})
                continue
            data = await upload.read()
            limit = self.max_size()
            if len(data) > limit:
                skipped.append({"filename": name, "reason": "too_large",
                                "detail": f"Maximum size: {limit // (1024 * 1024)}MB"})
                continue
            try:
                target, replaced = self._place(folder, name, on_conflict, taken, read, act)
            except FileRejected as refused:
                # "replace" over a file the caller may not change is that file's
                # owner's to decide; the rest of the drop still lands.
                skipped.append({"filename": name, "reason": "no_access" if refused.reason == "forbidden" else "exists"})
                continue
            content_type = upload.content_type or "application/octet-stream"
            file_id = str(uuid.uuid4())
            try:
                storage_key = await self.content.store(self.files.workspace_id(), file_id, basename(target), data)
            except ValueError as exc:
                skipped.append({"filename": name, "reason": "storage_error", "detail": str(exc)})
                continue
            record, change = self._add(file_id, target, data, content_type, storage_key, uploaded_by=uploaded_by,
                                       owner=owner, visibility=chosen, room=room, replaced=replaced)
            taken.add(target)
            changes.append(change)
            files.append(BatchFile(FileFacts.of(record), name, bool(replaced), self.access.file_metadata(held, record)))
        self._commit()
        return BatchUpload(files, skipped, changes)

    # -- folders ----------------------------------------------------------------

    def _make_folder(self, path: str, source: str, owner: str | None) -> FileChange:
        if self.files.in_folder(path):
            raise FileRejected("invalid", f'Folder "{path}" already exists')
        file_id = str(uuid.uuid4())
        # No other request may make the same folder between the check above and the add.
        storage_key = self._store_now(file_id, KEEP_FILE, b"")
        # Folders are shared structure; files carry their own visibility.
        self.files.add(NewFile(file_id, f"{path}/{KEEP_FILE}", "text/plain", 0, storage_key, source, owner,
                               "public", None), flush=False)
        return _change(FileChangeKind.FOLDER_CREATED, source, {"path": path})

    def make_folder(self, writer, path):
        """An empty folder: its zero-byte, public `.keep` record. Commits, then Boundary records the event."""
        change = self._make_folder(path, writer.label, owner_for(writer.reader, writer.source))
        self._commit()
        return change

    def _rename_folder(self, path: str, new_path: str, source: str, read: Check, act: Check) -> tuple[int, FileChange]:
        # Moving a folder inside itself would orphan every record under it.
        if new_path.startswith(f"{path}/"):
            raise FileRejected("invalid", "Cannot move a folder into itself")
        records = self._existing_folder(path, read, act)
        if self.files.in_folder(new_path):
            raise FileRejected("invalid", f'Folder "{new_path}" already exists')
        for record in records:
            record.filename = f"{new_path}/{record.filename[len(path) + 1:]}"
            self.files.save(record)
        return len(records), _change(FileChangeKind.FOLDER_RENAMED, source,
                                     {"path": path, "new_path": new_path, "count": len(records)})

    def rename_folder(self, writer, path, new_path):
        """Rename or move a folder by rewriting its records' path prefix. Commits, then Boundary
        records. A rename to the same path changes nothing and commits nothing: (0, None)."""
        if folder_rename_changes_nothing(path, new_path):
            return 0, None
        held = self.access.hold(writer.reader)
        moved = self._rename_folder(path, new_path, writer.label, self._readable(held), self._actable(held))
        self._commit()
        return moved

    def delete_folder(self, writer, path):
        """The legacy folder delete: every record deleted with no trash metadata, its public links
        revoked. Commits, then Boundary records."""
        held = self.access.hold(writer.reader)
        records = self._existing_folder(path, self._readable(held), self._actable(held))
        for record in records:
            record.status = "deleted"
            self.files.save(record)
        self.links.revoke([r.id for r in records])
        self._commit()
        return len(records), _change(FileChangeKind.FOLDER_DELETED, writer.label, {"path": path, "count": len(records)})

    # -- one file ---------------------------------------------------------------

    def _move(self, record: StoredFile, new_path: str, source: str, act: Check) -> FileChange | None:
        """Rename a file or move it to another folder: its updated event, or None when it is
        there already. A name another file has is refused rather than overwritten."""
        self._check_act([record], act, "this file")
        folder = normalize_folder_path(dirname(new_path)) if dirname(new_path) else ""
        name = sanitize_upload_name(basename(new_path))
        if folder is None or not name or basename(new_path) != name:
            raise FileRejected("invalid", "Invalid file name")
        target = f"{folder}/{name}" if folder else name
        if target == record.filename:
            return None
        if target in self.files.active_names():
            raise FileRejected("conflict", f'"{target}" already exists')
        previous = record.filename
        record.filename = target
        self.files.save(record)
        return _change(FileChangeKind.UPDATED, source, {
            "file_id": record.id, "filename": target, "previous_filename": previous,
            "content_type": record.content_type, "size": record.size,
        }, _target(record))

    def move_file(self, writer, file, path):
        """Rename one file or move it into an existing folder (found whatever its letter case).

        A folder's `.keep` record is not a file to move: not found. An unreadable file is not
        found; then only a caller whose credential holds the member role may move. A refused
        move rolls back; a move to where the file is commits nothing. Otherwise it commits,
        then Boundary records.
        """
        if basename(file.filename) == KEEP_FILE:
            raise FileRejected("missing", "File not found")
        held = self.access.hold(writer.reader)
        if not self.access.readable(held, file):
            raise FileRejected("missing", "File not found")
        if not self.access.credential_holds(writer.credential, "member"):
            raise FileRejected("forbidden", "Only workspace members can move files")
        raw = (path or "").strip().lstrip("/")
        folder_part, _, name = raw.rpartition("/")
        before = file.filename
        try:
            if not name:
                raise FileRejected("invalid", "Invalid file name")
            folder = ""
            if folder_part:
                folder = self.files.folder_named(folder_part)
                if not folder:
                    raise FileRejected("missing", f'Folder "{folder_part}" not found')
            target = f"{folder}/{name}" if folder else name
            # A file named like a folder beside it would hide one of them.
            if self.files.folder_named(target):
                raise FileRejected("conflict", f'"{target}" already exists')
            change = self._move(file, target, writer.label, self._actable(held))
        except FileRejected:
            self.work.rollback()
            raise
        if change is not None:
            self._commit()
        return Moved(file, before, held, change)

    def delete_file(self, writer, file):
        """The legacy one-file delete: no trash metadata, public links revoked, its event
        staged with the source "human:user". Commits only when the event was staged."""
        held = self.access.hold(writer.reader)
        if not self.access.readable(held, file):
            raise FileRejected("missing", "File not found")
        if not self.access.right(held, file, "act").allowed:
            raise FileRejected("forbidden", "No access to this file")
        file.status = "deleted"
        self.files.save(file)
        self.links.revoke([file.id])
        if self.events.stage(writer.credential, _change(FileChangeKind.DELETED, "human:user", {"file_id": file.id, "filename": file.filename})):
            self._commit()

    def set_file_visibility(self, writer, file, visibility):
        """Who sees a file: private, public, or (a room's file only) its room's people.

        Only who may manage the file may change it: not found when the caller cannot read
        it either. Commits even when nothing changed, with no file event and no public link
        revoked.
        """
        held = self.access.hold(writer.reader)
        if not self.access.manageable(held, file):
            if not self.access.readable(held, file):
                raise FileRejected("missing", "File not found")
            raise FileRejected("forbidden", "Only the file's owner or an admin can change who sees it")
        if visibility is not None:
            raw = (visibility or "").strip().lower()
            if raw in ("inherit", "", "null"):
                if not file.channel_name:
                    raise FileRejected("invalid", "Only files attached to a thread can inherit its visibility")
                file.visibility = None
            else:
                chosen = normalize_visibility(raw)
                if chosen not in ("private", "public"):
                    raise FileRejected("invalid", "visibility must be 'private', 'public' or 'inherit'")
                file.visibility = chosen
            self.files.save(file)
        self._commit()
        return held

    async def replace_file(self, writer, file, text, base_sha256):
        """A markdown file's new text, saved under a fresh content key.

        Refused when the text the editor opened (`base_sha256`) is not the stored one, and
        when the file changed while the new content was stored: that content is dropped.
        After the commit the old content is dropped; Boundary then records the update.
        """
        held = self.access.hold(writer.reader)
        if not self.access.readable(held, file):
            raise FileRejected("missing", "File not found")
        if kind_for(file.filename, file.content_type) != "markdown":
            raise FileRejected("invalid", "Only markdown files can be edited")
        if not self.access.right(held, file, "act").allowed:
            raise FileRejected("forbidden", "No permission to edit this file")
        data = text.encode("utf-8")
        limit = self.max_size()
        if len(data) > limit:
            raise FileRejected("invalid", too_large_message(limit))
        if base_sha256:
            try:
                current = await self.content.read_key(file.storage_key)
            except FileNotFoundError:
                current = b""
            if hashlib.sha256(current).hexdigest() != base_sha256.strip().lower():
                raise FileRejected("conflict",
                                   "This file changed since you opened it. Reload it to see the latest version.")
        # Links and grants use the file id. A fresh content key keeps an older
        # in-flight poster job from publishing stale bytes under the current key.
        old_key = file.storage_key
        new_key = await self._store(file.id, f"revision-{uuid.uuid4().hex}", data)

        async def discard(unreferenced):
            try:
                await self.content.drop(unreferenced)
            except Exception:
                logger.warning("Could not remove unreferenced object for file %s", file.id)

        try:
            changed = self.files.replace_content(file, old_key, new_key, len(data))
        except Exception:
            self.work.rollback()
            await discard(new_key)
            raise
        if not changed:
            self.work.rollback()
            await discard(new_key)
            raise FileRejected("conflict", "This file changed. Reload it before saving.")
        self._commit()
        # Only remove the superseded content after the new reference is durable.
        # A storage cleanup failure does not turn a committed edit into a failed save.
        await discard(old_key)
        change = _change(FileChangeKind.UPDATED, label_of(writer.reader), {
            "file_id": file.id, "filename": file.filename, "content_type": file.content_type, "size": file.size,
        }, _target(file))
        return Replaced(file, hashlib.sha256(data).hexdigest(), held, change)

    # -- the trash ----------------------------------------------------------------

    def _trash(self, file_ids: Iterable[str], paths: Iterable[str], source: str, read: Check,
               act: Check) -> tuple[list, list, list]:
        """Move files and folders to the trash: (entries, not_found, events).

        Anything already gone, or that the caller may not read, is reported in `not_found`
        rather than refused: a stale list on the client shouldn't block deleting the rest.
        One the caller may not act on refuses the whole request before anything changes.
        """
        now = datetime.now(timezone.utc)
        entries: list = []
        not_found: list = []
        planned: list = []   # (records, path, kind, event)
        claimed: set = set()  # ids already in a planned entry

        for file_id in file_ids or []:
            record = self.files.active(file_id)
            if not record or record.id in claimed or (read is not None and not read(record)):
                not_found.append(file_id)
                continue
            self._check_act([record], act, "this file")
            claimed.add(record.id)
            planned.append(([record], record.filename, "file", _change(
                FileChangeKind.DELETED, source, {"file_id": record.id, "filename": record.filename})))

        for raw_path in paths or []:
            folder = normalize_folder_path(raw_path)
            if not folder:
                not_found.append(raw_path)
                continue
            try:
                records = self._existing_folder(folder, read, act)
            except FileRejected as refused:
                if refused.reason != "missing":
                    raise
                not_found.append(raw_path)
                continue
            # A file (or folder) named earlier in the same request goes as that entry.
            records = [r for r in records if r.id not in claimed]
            if not records:
                not_found.append(raw_path)
                continue
            claimed.update(r.id for r in records)
            planned.append((records, folder, "folder", _change(
                FileChangeKind.FOLDER_DELETED, source, {"path": folder, "count": len(records)})))

        # Every check passed before anything changes: a refusal leaves it all as it was.
        events = []
        for records, path, kind, event in planned:
            trash_id = str(uuid.uuid4())
            for record in records:
                record.status = "deleted"
                record.deleted_at = now
                record.trash_id = trash_id
                record.trash_path = path
                self.files.save(record)
            self.links.revoke([r.id for r in records])
            counted = [r for r in records if basename(r.filename) != KEEP_FILE]
            entries.append({"trash_id": trash_id, "kind": kind, "path": path, "name": basename(path),
                            "file_count": len(counted), "size": sum(r.size or 0 for r in counted)})
            events.append(event)
        return entries, not_found, events

    def trash(self, writer, file_ids, paths):
        """Commits, then Boundary records one event per entry."""
        held = self.access.hold(writer.reader)
        moved = self._trash(file_ids, paths, writer.label, self._readable(held), self._actable(held))
        self._commit()
        return moved

    def _selection(self, trash_ids: Iterable[str] | None, read: Check, act: Check) -> tuple[dict, list]:
        """The trash entries a restore or purge names (None: all of them), record by record:
        ({trash_id: its records}, the asked-for ids not found).

        An entry none of whose records the caller may read is not found (with None, it is
        left out). Refused when the caller may not act on a record of a named entry, seen or
        not: an entry, like the folder it may be, changes whole or not at all.
        """
        wanted = None if trash_ids is None else set(trash_ids)
        grouped: dict = {}
        for record in self.files.trashed():
            if wanted is None or trash_key(record) in wanted:
                grouped.setdefault(trash_key(record), []).append(record)
        if read is not None:
            grouped = {k: g for k, g in grouped.items() if any(read(r) for r in g)}
        self._check_act([r for g in grouped.values() for r in g], act,
                        "this trash entry" if len(grouped) == 1 else "these trash entries")
        return grouped, sorted((wanted or set()) - set(grouped))

    def _restore(self, trash_ids: Iterable[str] | None, source: str, read: Check, act: Check) -> tuple:
        """Put trash entries back (None: all of them): (entries, not_found, events). A name taken
        in the meantime gives the restored file the next free "(2)" name."""
        grouped, not_found = self._selection(trash_ids, read, act)
        if not grouped:
            return [], not_found, []
        taken = self.files.active_names()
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
                self.files.save(record)
                taken.add(target)
            counted = [r for r in group if basename(r.filename) != KEEP_FILE]
            entries.append({"trash_id": trash_id, "file_count": len(counted), "renamed_count": renamed,
                            "files": [{"id": r.id, "filename": r.filename} for r in counted]})
        events = [_change(FileChangeKind.RESTORED, source, {"trash_id": e["trash_id"], "count": e["file_count"]})
                  for e in entries]
        return entries, not_found, events

    def restore(self, writer, trash_ids):
        """Commits only when an entry was restored; Boundary then records one event per entry.
        An entry is restored when the caller may read one of its records."""
        held = self.access.hold(writer.reader)
        restored = self._restore(trash_ids, writer.label, self._readable(held), self._actable(held))
        if restored[0]:
            self._commit()
        return restored

    async def purge(self, writer, trash_ids):
        """Trash entries deleted for good. Each record's content is dropped before the commit,
        a failed drop only counted; the records are then deleted and committed together, and
        Boundary records one purge event when there was any record."""
        held = self.access.hold(writer.reader)
        grouped, not_found = self._selection(trash_ids, self._readable(held), self._actable(held))
        records = [r for group in grouped.values() for r in group]
        purged: set = set()
        errors = 0
        for record in records:
            try:
                await self.content.drop(record.storage_key)
            except Exception:  # noqa: BLE001: a missing object is what the purge wants
                errors += 1
                logger.warning("Trash purge: could not delete %s", record.storage_key, exc_info=True)
            purged.add(trash_key(record))
            self.files.remove(record)
        self._commit()
        change = _change(FileChangeKind.TRASH_PURGED, writer.label, {"count": len(records)}) if records else None
        return Purged(len(records), len(purged), errors, not_found, change)

    # -- bots ---------------------------------------------------------------------

    def bot_may_write(self, owner_email):
        """A bot changes Files only while it has an owner who is still in the team (any role)."""
        owner = (owner_email or "").strip().lower()
        if not owner:
            raise NoFileWrites("You have no owner in this team, so you cannot change Files.")
        if self.access.person(owner).role is None:
            raise NoFileWrites("Your owner is no longer in this team, so you cannot change Files.")

    def _destination(self, value: str, create: bool) -> str:
        """The existing folder `value` names (its own letter case), or `value` itself with `create`."""
        if not value:
            return ""
        found = self.files.folder_named(value)
        if found:
            return found
        if not create:
            raise FileRejected("missing", f'Files has no folder "{value}". Call again with create_folder true to make it.')
        return value

    async def bot_upload(self, agent_name, owner_email, wake, upload):
        """workspace_upload_file: text, base64 or a URL into a folder, always under a free name.

        The default folder is where a file sent in the wake's chat goes. An assistant note's
        room keeps the file private and commits it through the note with no event; otherwise
        the upload commits and Boundary records its event. A refusal rolls back.
        """
        self.bot_may_write(owner_email)
        try:
            return await self._bot_upload(agent_name, owner_email, wake, upload)
        except FileRejected:
            self.work.rollback()
            raise

    async def _bot_upload(self, agent_name, owner_email, wake, upload):
        given = [value for value in (upload.text, upload.base64, upload.url) if value is not None]
        if len(given) != 1:
            raise FileRejected("invalid", "Give exactly one of text, base64 or url.")
        raw = upload.folder or ""
        folder = normalize_folder_path(raw) if raw.strip("/ ") else ""
        if folder is None:
            raise FileRejected("invalid", "That is not a folder path.")
        folder = self._destination(folder, upload.create_folder)
        room = wake.room
        if not folder:
            # No folder named: where a file sent in this chat goes, so bots stop
            # filling the top level.
            if room and self.notes.is_note_room(room):
                owner = self.notes.owner(room)
                dm_with, in_room = (f"human:{owner}" if owner else None), None
            elif room:
                dm_with, in_room = None, room
            else:
                # A one-to-one chat with this bot: the person who wrote to it.
                dm_with, in_room = (wake.sender if wake.sender.startswith("human:") else None), None
            folder = self.placement.folder(AgentReader(agent_name, owner_email), in_room, dm_with) or ""

        name = upload.name
        content_type = (upload.content_type or "").strip() or None
        if upload.text is not None:
            data = upload.text.encode("utf-8")
        elif upload.base64 is not None:
            try:
                data = base64.b64decode(upload.base64, validate=True)
            except (binascii.Error, ValueError):
                raise FileRejected("invalid", "Invalid base64 content")
        else:
            data, fetched_type, url_name = await self.downloads.fetch(upload.url.strip())
            name = name or url_name
            content_type = content_type or fetched_type
        limit = self.max_size()
        if len(data) > limit:
            raise FileRejected("invalid", too_large_message(limit), {"error_code": "too_large"})
        leaf = sanitize_upload_name(name or "")
        if not leaf:
            raise FileRejected("invalid", "Give the file a name, e.g. \"notes.md\".")
        if not content_type:
            guessed = mimetypes.guess_type(leaf)[0]
            content_type = guessed or ("text/plain" if upload.text is not None else "application/octet-stream")

        note = self.notes.room(room, agent_name)
        if note is not None:
            visibility, channel_name = "private", None
        elif upload.visibility in ("public", "private"):
            visibility, channel_name = upload.visibility, None
        elif room:
            visibility, channel_name = None, room   # the room's people, as a file put into a thread on the web
        else:
            visibility, channel_name = "private", None

        target, _ = self._place(folder, leaf, "rename", self.files.active_names(), None, None)
        file_id = str(uuid.uuid4())
        # No other request may take the free name between the check above and the add.
        storage_key = self._store_now(file_id, basename(target), data)
        source = f"openagents:{agent_name}"
        record, change = self._add(file_id, target, data, content_type, storage_key, uploaded_by=source, owner=source,
                                   visibility=visibility, room=channel_name,
                                   source_url=upload.url.strip() if upload.url is not None else None)
        if note is not None:
            await self.notes.commit(note, storage_key)
        else:
            self._commit()
        return BotUploaded(record, target, leaf, content_type, visibility, [] if note is not None else [change])

    async def bot_change(self, agent_name, owner_email, change):
        """workspace_manage_files: create_folder, move, trash or restore, never purge.

        The bot's rights decide, without its owner's when other people may call it. Restore
        needs every record of the entry readable. Each change commits, then Boundary records
        its events; a refusal rolls back.
        """
        self.bot_may_write(owner_email)
        bot = self.bot_reader(agent_name, owner_email)
        try:
            return await self._bot_change(bot, f"openagents:{agent_name}", change)
        except FileRejected:
            self.work.rollback()
            raise

    async def _bot_change(self, bot: BotReader, source: str, change: BotChange) -> BotChanged:
        read, act = self._bot_may(bot, "read"), self._bot_may(bot, "act")
        raw = (change.path or "").strip().strip("/")
        file_id = change.file_id

        if change.action == "create_folder":
            path = normalize_folder_path(raw)
            if not path:
                raise FileRejected("invalid", "Give the folder's path, e.g. \"Reports/2026\".")
            existing = self.files.folder_named(path)
            if existing:
                raise FileRejected("invalid", f'Folder "{existing}" already exists')
            made = self._make_folder(path, source, source)
            self._commit()
            return FolderMade(path, [made])

        if change.action == "restore":
            trash_id = (change.trash_id or "").strip()
            if not trash_id:
                raise FileRejected("invalid", "Give the trash_id workspace_list_files lists with trash true.")
            entry = [r for r in self.files.trashed() if trash_key(r) == trash_id]
            if not entry or not all(read(r) for r in entry):
                raise FileRejected("missing", "No trash entry with that trash_id that you may see.")
            entries, _, events = self._restore([trash_id], source, None, act)
            self._commit()
            return EntryRestored(entries[0], events)

        if change.action not in ("move", "trash"):
            raise FileRejected("invalid", "action is one of create_folder, move, trash, restore.")

        record = self._bot_find(file_id, None if file_id else raw)
        if record is not None and not read(record):
            record = None
        folder = None
        if record is None:
            if file_id or not raw:
                raise FileRejected("missing", "No file there that you may see." if (file_id or raw)
                                   else "Give a path or a file_id.")
            folder = normalize_folder_path(raw)
            folder = self.files.folder_named(folder) if folder else None
            if not folder or not any(read(r) for r in self.files.in_folder(folder)):
                raise FileRejected("missing", f'No file or folder "{raw}" that you may see.')

        if change.action == "trash":
            if record is not None:
                entries, _, events = self._trash([record.id], [], source, None, act)
            else:
                entries, _, events = self._trash([], [folder], source, None, act)
            self._commit()
            return EntryTrashed(entries[0], events)

        to = (change.to or "").strip()
        if not to.strip("/"):
            raise FileRejected("invalid", "Give the new path in to.")
        if record is not None:
            into = normalize_folder_path(to)
            if into is None:
                raise FileRejected("invalid", "That is not a path.")
            existing = self.files.folder_named(into)
            if to.endswith("/") or existing:
                target = f"{self._destination(into, change.create_folder)}/{basename(record.filename)}"
            else:
                parent = self._destination(dirname(into), change.create_folder)
                target = f"{parent}/{basename(into)}" if parent else basename(into)
            before = record.filename
            moved = self._move(record, target, source, act)
            if moved is None:
                return FileInPlace(before)
            self._commit()
            return FileMoved(record.filename, before, [moved])

        new = normalize_folder_path(to)
        if new is None:
            raise FileRejected("invalid", "That is not a folder path.")
        parent = self._destination(dirname(new), change.create_folder)
        new = f"{parent}/{basename(new)}" if parent else basename(new)
        if new == folder:
            return FolderInPlace(folder)
        count, renamed = self._rename_folder(folder, new, source, None, act)
        self._commit()
        return FolderMoved(new, folder, count, [renamed])

    def _bot_find(self, file_id: str | None, path: str | None) -> StoredFile | None:
        """The active file a file_id or path names, folder markers excluded."""
        record = None
        if file_id and file_id.strip():
            record = self.files.active(file_id.strip())
        elif path and path.strip("/ "):
            record = self.files.at_path(path.strip().strip("/"))
        if record is None or basename(record.filename) == KEEP_FILE:
            return None
        return record
