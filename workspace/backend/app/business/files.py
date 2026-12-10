"""Files reads: listing, browsing, the trash, opening a file and the files a message carries.

The read decisions are made here: who sees which record, a bot's rights, which
attached files go with a message, and whether every reader of a bot's post can
open what it attaches. The adapters answer the access facts (FileAccess) and
the records (Files) unchanged from the access model; the stored bytes come
through FileContent, and a caller reaches them only through the OpenedFile that
a read decision returns.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from app.business.file_types import FILTER_GROUPS, KIND_GROUPS, kind_for

KEEP_FILE = ".keep"
#: Files listed inline on a trash entry before it just reports a count.
TRASH_PREVIEW_FILES = 10
#: Attached files that go with one message, in the message's order.
MAX_ATTACHED_FILES = 5
#: How far back the sender's own earlier message with files still counts.
EARLIER_ATTACHMENTS_MS = 15 * 60 * 1000

#: Why Files turns a request down: "missing" (not there, or not visible to the caller),
#: "forbidden", "invalid", "conflict" (a name or version taken), "gone" (an assistant
#: note's room that no longer exists) and "unavailable" (the store of assistant notes'
#: rooms cannot be reached).
FileError = Literal["missing", "forbidden", "invalid", "conflict", "gone", "unavailable"]


class FileRejected(ValueError):
    """A request Files turns down. `data` is the detail a client reads beside the message."""

    def __init__(self, reason: FileError, message: str, data: dict | None = None):
        self.reason = reason
        self.message = message
        self.data = data
        super().__init__(message)


@dataclass(frozen=True)
class PersonReader:
    """A person: signed in with an email, or a visitor the Workspace lets in without one.
    `role` is the person's role in the Workspace, None when they have none. A visitor
    without an email has no role."""

    email: str | None = None
    role: str | None = None

    def __post_init__(self):
        if self.role is not None and not (self.email or "").strip():
            raise ValueError("A person without an email has no role")


@dataclass(frozen=True)
class AgentReader:
    """A member agent, and the person who owns it when it has an owner."""

    agent_name: str
    owner_email: str | None = None

    def __post_init__(self):
        if not self.agent_name:
            raise ValueError("An agent reader is named")


@dataclass(frozen=True)
class MachineReader:
    """A machine credential. A legacy one acts under the name of a member agent without an owner."""

    agent_name: str | None = None


#: The caller a read decision is made for.
FileReader = PersonReader | AgentReader | MachineReader


def reader_of(kind: str, *, email: str | None = None, role: str | None = None, agent_name: str | None = None,
                owner_email: str | None = None) -> FileReader:
    """The reader for a caller described field by field, as the access model describes one.

    Refuses a combination no caller has: an agent without a name, a person with a
    role but no email, or facts of one kind of caller on another (a machine with a
    role, a person with an owner).
    """
    if kind == "human" and agent_name is None and owner_email is None and ((email or "").strip() or role is None):
        return PersonReader(email, role)
    if kind == "agent" and agent_name and email is None and role is None:
        return AgentReader(agent_name, owner_email)
    if kind == "machine" and email is None and role is None and owner_email is None:
        return MachineReader(agent_name)
    raise ValueError(f"No {kind} reader has these facts")


class HeldReader(Protocol):
    """A reader that FileAccess.hold keeps for one operation. Every access fact asked
    with the same HeldReader uses the group memberships first read for it."""

    agent_name: str | None


Reader = FileReader | HeldReader


@dataclass(frozen=True)
class BotReader:
    """A bot reading Files: its own rights and its owner's, unless other people may call it.

    `reader` is held for the bot's whole tool call, so the Files query and every exact
    check in that call use the same group memberships.
    """

    reader: HeldReader
    shared: bool


class StoredFile(Protocol):
    id: str
    workspace_id: str
    filename: str
    content_type: str | None
    size: int | None
    storage_key: str
    uploaded_by: str | None
    owner: str | None
    visibility: str | None
    channel_name: str | None
    status: str
    created_at: datetime | None
    trash_id: str | None
    trash_path: str | None
    deleted_at: datetime | None


@dataclass(frozen=True)
class RightFact:
    allowed: bool
    inherited_from_owner: bool


@dataclass(frozen=True)
class RoomAudience:
    """Who reads a room: everyone in the team when it is public, else these people."""

    public: bool
    readers: tuple[FileReader, ...] = ()


@dataclass(frozen=True)
class StorageUsage:
    active_bytes: int
    trash_bytes: int


@dataclass(frozen=True)
class FileQuery:
    status: str = "active"
    channel_name: str | None = None
    uploaded_by: str | None = None
    offset: int = 0
    limit: int = 50


@dataclass(frozen=True)
class FilePage:
    files: list[StoredFile]
    total: int
    metadata: dict[str, dict]
    storage: StorageUsage | None


@dataclass(frozen=True)
class BrowseQuery:
    path: str = ""
    recursive: bool = False
    include: str = "both"
    q: str | None = None
    type_group: str | None = None
    sort: str = "name"
    order: str | None = None
    offset: int = 0
    limit: int = 100


@dataclass(frozen=True)
class BrowsedFile:
    file: StoredFile
    relative: str

    @property
    def kind(self) -> str:
        return kind_for(self.file.filename, self.file.content_type)

    @property
    def group(self) -> str:
        return KIND_GROUPS[self.kind]


@dataclass(frozen=True)
class BrowsedFolder:
    """A folder under the browsed folder `base` ('' for the Workspace root)."""

    base: str
    relative_path: str
    file_count: int
    folder_count: int
    total_count: int

    @property
    def path(self) -> str:
        return f"{self.base}/{self.relative_path}" if self.base else self.relative_path

    @property
    def name(self) -> str:
        return basename(self.relative_path)

    @property
    def depth(self) -> int:
        return self.relative_path.count("/")


@dataclass(frozen=True)
class Browse:
    path: str
    recursive: bool
    folders: list[BrowsedFolder]
    files: list[BrowsedFile]
    metadata: dict[str, dict]
    total: int
    type_counts: dict[str, int]


# ---------------------------------------------------------------------------
# Names, folders and the trash
# ---------------------------------------------------------------------------

def basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def dirname(path: str) -> str:
    """The folder a path lives in — '' for a file at the root."""
    return path.rsplit("/", 1)[0] if "/" in path else ""


def normalize_folder_path(path: str) -> str | None:
    """Strip stray slashes and reject anything that could escape the workspace."""
    cleaned = (path or "").strip().strip("/")
    if not cleaned:
        return None
    segments = cleaned.split("/")
    for segment in segments:
        if not segment or segment in (".", "..") or "\\" in segment:
            return None
    return "/".join(segments)


def trash_key(record) -> str:
    """The entry a deleted record belongs to — its own id if it predates trash."""
    return record.trash_id or record.id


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


def readable_statuses(trashed: bool) -> tuple[str, ...]:
    """The record states a read opens: the download also opens a trashed file."""
    return ("active", "deleted") if trashed else ("active",)


def too_large_message(limit: int) -> str:
    return f"File too large. Maximum size: {limit // (1024 * 1024)}MB"


# ---------------------------------------------------------------------------
# Driven ports
# ---------------------------------------------------------------------------

class Files(Protocol):
    """The Workspace's file records, in the scope's Workspace, except `by_id`."""

    # [DRIVEN-PORT]: Files.workspace_id()
    def workspace_id(self) -> str:
        """Concept: a file's place, name and state.
        Contract: names the Workspace of the operation's scope.
        """

    # [DRIVEN-PORT]: Files.by_id(file_id)
    def by_id(self, file_id: str) -> StoredFile | None:
        """Concept: a file's place, name and state.
        Contract: returns the record with this id in any Workspace, in any state: the caller is not known
        yet. None when there is none. No lock.
        """

    # [DRIVEN-PORT]: Files.get(file_id)
    def get(self, file_id: str) -> StoredFile | None:
        """Concept: a file's place, name and state.
        Contract: returns the record with this id in the Workspace, in any state, or None.
        """

    # [DRIVEN-PORT]: Files.active(file_id)
    def active(self, file_id: str) -> StoredFile | None:
        """Concept: a file's place, name and state.
        Contract: returns the active record with this id in the Workspace, or None.
        """

    # [DRIVEN-PORT]: Files.at_path(path)
    def at_path(self, path: str) -> StoredFile | None:
        """Concept: a file's place, name and state.
        Contract: returns the first active record at exactly `path`, in no set order, or None.
        """

    # [DRIVEN-PORT]: Files.page(reader, query)
    def page(self, reader: Reader, query: FileQuery) -> tuple[list[StoredFile], int]:
        """Concept: a file's place, name and state.
        Contract: returns one page of the records `reader` may read, in the query's state and with its room
        and uploader filters, newest first, and their total. The reader's read rule runs in the query, so
        the total and the page are exact.
        """

    # [DRIVEN-PORT]: Files.under(reader, folder)
    def under(self, reader: Reader, folder: str | None) -> list[StoredFile]:
        """Concept: a file's place, name and state.
        Contract: returns every active record `reader` may read, inside `folder` at any depth or in the
        whole Workspace. The reader's read rule runs in the query.
        """

    # [DRIVEN-PORT]: Files.trashed()
    def trashed(self) -> list[StoredFile]:
        """Concept: a file's place, name and state.
        Contract: returns every deleted record of the Workspace, with no read rule applied. Files keeps the
        records the reader may read through `FileAccess.visible`, in memory.
        """

    # [DRIVEN-PORT]: Files.bot_reach(bot, status, folder, by_name)
    def bot_reach(self, bot: HeldReader, status: str, folder: str | None, by_name: bool) -> list[StoredFile]:
        """Concept: a file's place, name and state.
        Contract: returns the records in the given state, in `folder` when given, that the bot or its owner
        may read, ordered by name when `by_name`: a superset the exact check narrows with the bot's right
        on each record.
        """

    # [DRIVEN-PORT]: Files.usage()
    def usage(self) -> StorageUsage:
        """Concept: a file's place, name and state.
        Contract: returns the bytes of the Workspace's active records and of its deleted records.
        """

    # [DRIVEN-PORT]: Files.folder_named(path)
    def folder_named(self, path: str) -> str | None:
        """Concept: a file's place, name and state.
        Contract: returns the folder at `path` that holds an active record, found whatever its letter case:
        that folder's own path, or None.
        """


class FileContent(Protocol):
    # [DRIVEN-PORT]: FileContent.load(file)
    def load(self, file: StoredFile) -> bytes:
        """Concept: a file's content.
        Contract: returns the stored bytes of the file. Content that is missing answers "not found".
        """

    # [DRIVEN-PORT]: FileContent.open(file, span)
    def open(self, file: StoredFile, span: tuple[int, int] | None):
        """Concept: a file's content.
        Contract: returns a readable handle on the stored bytes, `span` inclusive, or all of them. Content
        that is missing answers "not found"; stored content whose size differs from the record's answers a
        size mismatch.
        """

    # [DRIVEN-PORT]: FileContent.store(workspace_id, file_id, name, data)
    async def store(self, workspace_id: str, file_id: str, name: str, data: bytes) -> str:
        """Concept: a file's content.
        Contract: saves new content before a record refers to it: its storage key. ValueError when the
        store refuses the name. The operation waits for the store without holding the event loop, so
        another request may run meanwhile.
        Not guaranteed: one change across both stores: an operation that fails after `store` leaves stored
        content with no file record unless it drops it.
        """

    # [DRIVEN-PORT]: FileContent.store_now(workspace_id, file_id, name, data)
    def store_now(self, workspace_id: str, file_id: str, name: str, data: bytes) -> str:
        """Concept: a file's content.
        Contract: `store`, on the calling thread. Called on the event loop it holds the loop until the
        content is saved, so no other request runs between the operation's name check and its record write.
        ValueError as `store`.
        Not guaranteed: as `store`.
        """

    # [DRIVEN-PORT]: FileContent.read_key(storage_key)
    async def read_key(self, storage_key: str) -> bytes:
        """Concept: a file's content.
        Contract: returns the content under a storage key. FileNotFoundError when there is none.
        """

    # [DRIVEN-PORT]: FileContent.drop(storage_key)
    async def drop(self, storage_key: str) -> None:
        """Concept: a file's content.
        Contract: deletes the content under a storage key. It raises when the store cannot.
        """

    # [DRIVEN-PORT]: FileContent.poster(file_id, storage_key, size, requester)
    def poster(self, file_id: str, storage_key: str, size: int | None, requester: tuple[str, str]):
        """Concept: a file's content.
        Contract: makes a video file's poster image in the slot of `requester`, or answers that the poster
        worker is busy.
        """


@dataclass(frozen=True)
class RequestCredential:
    """The credentials a request presented: its Workspace token (X-Workspace-Token) and its
    Authorization header, each None when the request sent none."""

    token: str | None
    authorization: str | None


class FileAccess(Protocol):
    # [DRIVEN-PORT]: FileAccess.hold(reader)
    def hold(self, reader: Reader) -> HeldReader:
        """Concept: who may read or change a file.
        Contract: returns `reader` kept for one operation: the facts asked with the result share its group
        memberships, first read for it. A fact asked with a reader that is not held reads the group
        memberships again.
        """

    # [DRIVEN-PORT]: FileAccess.readable(reader, file)
    def readable(self, reader: Reader, file: StoredFile) -> bool:
        """Concept: who may read or change a file.
        Contract: answers the access model's read right on the file for a person, an agent or a machine
        credential.
        Not guaranteed: that the right stays true after the request's transaction.
        """

    # [DRIVEN-PORT]: FileAccess.visible(reader, files)
    def visible(self, reader: Reader, files: Sequence[StoredFile]) -> list[StoredFile]:
        """Concept: who may read or change a file.
        Contract: keeps the files of the list that the reader may read.
        Not guaranteed: that a right stays true after the request's transaction.
        """

    # [DRIVEN-PORT]: FileAccess.right(reader, file, right)
    def right(self, reader: Reader, file: StoredFile, right: str) -> RightFact:
        """Concept: who may read or change a file.
        Contract: answers the access model's named right on the file for the reader, and whether the right
        is inherited from an agent's owner.
        Not guaranteed: that the right stays true after the request's transaction.
        """

    # [DRIVEN-PORT]: FileAccess.manageable(reader, file)
    def manageable(self, reader: Reader, file: StoredFile) -> bool:
        """Concept: who may read or change a file.
        Contract: answers whether the reader may change who sees the file, by the access model's manage
        right: its owner, an admin, a machine credential or a holder of the share right.
        """

    # [DRIVEN-PORT]: FileAccess.metadata(reader, files)
    def metadata(self, reader: Reader, files: Sequence[StoredFile]) -> dict[str, dict]:
        """Concept: who may read or change a file.
        Contract: returns, by file id, each file's owner and its effective visibility for the reader.
        """

    # [DRIVEN-PORT]: FileAccess.file_metadata(reader, file)
    def file_metadata(self, reader: Reader, file: StoredFile) -> dict:
        """Concept: who may read or change a file.
        Contract: returns the file's owner and its effective visibility for the reader.
        """

    # [DRIVEN-PORT]: FileAccess.bot_shared(agent_name)
    def bot_shared(self, agent_name: str) -> bool:
        """Concept: who may read or change a file.
        Contract: answers whether anyone other than the bot's owner may call it.
        """

    # [DRIVEN-PORT]: FileAccess.participant(address)
    def participant(self, address: str) -> FileReader | None:
        """Concept: who may read or change a file.
        Contract: returns the person (human:<email>), with their Workspace role, or the member agent
        (openagents:<name>), with its owner, that an address names. None for any other address and for an
        agent that is not a member.
        """

    # [DRIVEN-PORT]: FileAccess.person(email)
    def person(self, email: str) -> FileReader:
        """Concept: who may read or change a file.
        Contract: returns the person the email names, with their Workspace role, which may be none.
        """

    # [DRIVEN-PORT]: FileAccess.room_audience(room)
    def room_audience(self, room) -> RoomAudience:
        """Concept: who may read or change a file.
        Contract: says whether everyone in the team reads the room, or else which people do: its
        participants and its owner, each with their Workspace role.
        """

    # [DRIVEN-PORT]: FileAccess.user_id(email)
    def user_id(self, email: str) -> str:
        """Concept: who may read or change a file.
        Contract: returns the signed-in person's user id. It raises when no user has the email.
        """

    # [DRIVEN-PORT]: FileAccess.connection(credential)
    def connection(self, credential: str) -> str | None:
        """Concept: who may read or change a file.
        Contract: returns the unscoped connection of the Workspace that a credential names, never the
        shared Workspace credential; None when there is none.
        """

    # [DRIVEN-PORT]: FileAccess.credential_holds(credential, role)
    def credential_holds(self, credential: RequestCredential, role: str) -> bool:
        """Concept: who may read or change a file.
        Contract: answers whether the request's credentials hold at least `role` in the Workspace, by the
        existing Access rule. A request that sent neither holds what that rule gives no credential.
        """


# ---------------------------------------------------------------------------
# Opened files
# ---------------------------------------------------------------------------

class OpenedFile:
    """A file that the read operation let its reader open, on the record it decided on.

    The stored bytes of a file are reached only through an OpenedFile.
    `metadata` is the reader's access metadata on the file when the read asked for it.
    """

    def __init__(self, file: StoredFile, content: FileContent, metadata: dict | None = None):
        self.file = file
        self.metadata = metadata
        self._content = content

    def load(self) -> bytes:
        return self._content.load(self.file)

    def open(self, span: tuple[int, int] | None):
        """A readable handle on the stored bytes, `span` inclusive, or all of them."""
        return self._content.open(self.file, span)

    def poster(self, requester: tuple[str, str]) -> Callable[[], object]:
        """The video poster job for this file in the slot of `requester`. The record's facts are
        taken now, so the job runs after the caller has released its database session."""
        file_id, storage_key, size = self.file.id, self.file.storage_key, self.file.size
        return lambda: self._content.poster(file_id, storage_key, size, requester)


class AttachedFile(OpenedFile):
    """An attached file that goes with a message, under the name it was sent as."""

    def __init__(self, file: StoredFile, content: FileContent, name: str):
        super().__init__(file, content)
        self.name = name


# ---------------------------------------------------------------------------
# Driving port
# ---------------------------------------------------------------------------

class FilesPort(Protocol):
    # [DRIVING-PORT]: FilesPort.list_files(reader, query)
    def list_files(self, reader: FileReader, query: FileQuery) -> FilePage:
        """Use case: F1.6.
        Concept: a page of the Workspace's files.
        Contract: returns one page of the records the reader may read, newest first, with their total,
        each record's owner and effective visibility for the reader and, on the first page, the storage
        usage. It opens no unit of work and takes no lock.
        """

    # [DRIVING-PORT]: FilesPort.browse(reader, query)
    def browse(self, reader: FileReader, query: BrowseQuery) -> Browse:
        """Use case: F1.7.
        Concept: what is inside one folder.
        Contract: returns the folder's subfolders and its files that the reader may read, with their
        counts; paging applies to files only. It refuses an include, sort, order or type it does not know
        and a path that is not valid ("invalid"). It opens no unit of work.
        """

    # [DRIVING-PORT]: FilesPort.list_trash(reader)
    def list_trash(self, reader: FileReader) -> list[dict]:
        """Use case: F1.8.
        Concept: the Workspace's trash.
        Contract: returns the trash entries of the deleted records the reader may read; a machine
        credential sees all of them. It opens no unit of work.
        """

    # [DRIVING-PORT]: FilesPort.locate(file_id, *, trashed, movable)
    def locate(self, file_id: str, *, trashed: bool = False, movable: bool = False) -> StoredFile:
        """Use case: F1.9.
        Concept: the record a file id names.
        Contract: returns the record a file id names in any Workspace, before the caller is known, or
        FileRejected "missing" when there is none in a readable state. With `movable`, a folder's `.keep`
        record is refused as missing. The caller's credentials are then checked against the Workspace of
        this record.
        """

    # [DRIVING-PORT]: FilesPort.read_file(reader, file, *, details)
    def read_file(self, reader: FileReader, file: StoredFile, *, details: bool = False) -> OpenedFile:
        """Use case: F1.9.
        Concept: a file opened for a reader.
        Contract: returns the located `file` opened for `reader`, or FileRejected "forbidden" when the
        reader may not read it; with its metadata when `details`. The stored bytes are reached only through
        the result.
        """

    # [DRIVING-PORT]: FilesPort.details(reader, file)
    def details(self, reader: Reader, file: StoredFile) -> dict:
        """Use case: F1.1, F1.2, F1.3, F1.4, F1.5.
        Concept: a reader's access metadata on a file.
        Contract: returns the reader's access metadata on a file a write returned: its owner, effective
        visibility and whether the reader may manage it.
        """

    # [DRIVING-PORT]: FilesPort.poster_owner(reader, credential)
    def poster_owner(self, reader: FileReader, credential: str | None) -> tuple[str, str]:
        """Use case: F1.9.
        Concept: whose slot a video poster is made in.
        Contract: returns a signed-in person's slot, else that of the connection the credential names
        (never the shared Workspace credential), else the Workspace's. The slot follows the verified
        credential, not a name a token holder may choose.
        """

    # [DRIVING-PORT]: FilesPort.bot_reader(agent_name, owner_email)
    def bot_reader(self, agent_name: str, owner_email: str | None) -> BotReader:
        """Use case: F1.9.
        Concept: a bot reading Files.
        Contract: returns the bot as a reader held for its whole tool call, with its owner, and whether
        anyone other than its owner may call it.
        """

    def bot_may(self, bot: BotReader, file: StoredFile, right: str) -> bool:
        """Whether the bot holds the right on the file. A shared bot cannot use the access it inherits from
        its owner.
        """

    # [DRIVING-PORT]: FilesPort.bot_read(bot, file_id, path)
    def bot_read(self, bot: BotReader, file_id: str | None, path: str | None) -> OpenedFile | None:
        """Use case: F1.9.
        Concept: a file a bot opens.
        Contract: returns the active file a file id or a path names, opened, when the bot may read it; None
        when there is none, when it is a folder's `.keep` record, or when the bot may not read it.
        """

    # [DRIVING-PORT]: FilesPort.bot_folder(folder)
    def bot_folder(self, folder: str) -> str:
        """Use case: F1.6.
        Concept: the folder a bot's listing names.
        Contract: returns the folder a bot's listing names, in the letter case Files holds it, or as named.
        """

    # [DRIVING-PORT]: FilesPort.bot_files(bot, folder)
    def bot_files(self, bot: BotReader, folder: str) -> list[StoredFile]:
        """Use case: F1.6.
        Concept: the files a bot may list.
        Contract: returns the active records in the folder, or in the whole Workspace, that the bot may
        read, by name.
        """

    # [DRIVING-PORT]: FilesPort.bot_trash(bot)
    def bot_trash(self, bot: BotReader) -> list[dict]:
        """Use case: F1.8.
        Concept: the trash as a bot sees it.
        Contract: returns the trash entries of the deleted records the bot may read.
        """

    # [DRIVING-PORT]: FilesPort.post_attachments(agent_name, owner_email, wanted, room, reader_address)
    def post_attachments(self, agent_name: str, owner_email: str | None, wanted, room,
                         reader_address: str | None) -> list[StoredFile]:
        """Use case: R3.1.
        Concept: the files a bot's post carries.
        Contract: returns the files a bot's post carries, each once, in the order asked for. Each is found
        by file id or path with the bot's rights, as the bot reads a file: one it may not read is answered
        as one that is not there ("missing"). It refuses a list that is not file ids or paths ("invalid"),
        a file over the size limit ("invalid") and a file that a reader of the post could not open
        ("forbidden"): `room` is None for a direct message, whose one reader is `reader_address`. The
        bot's reader is settled only once the post asks for files. BotPosts also calls it.
        """

    # [DRIVING-PORT]: FilesPort.attached_items(items, earlier)
    def attached_items(self, items: list[dict], earlier: Callable[[int], Iterable[list[dict]]] | None) -> list[dict]:
        """Use case: R5.3.
        Concept: the files a message carries.
        Contract: returns the message's attachment entries, or, for a message with no files of its own
        that is not given to another reader, those of the sender's newest earlier message with files in the
        same room from the 15 minutes before it, searching only the sender's five newest messages there.
        `earlier(window_ms)` gives the attachment entries of the sender's messages in that window, newest
        first; None when the message cannot be placed; the caller reads the room for them. It reads no
        store.
        """

    # [DRIVING-PORT]: FilesPort.attached_files(sender, reader, items)
    def attached_files(self, sender: str, reader: str | None, items: list[dict]) -> list[AttachedFile]:
        """Use case: R5.3.
        Concept: the files a message carries.
        Contract: returns each attached file both the sender and the reader may read, at most
        MAX_ATTACHED_FILES, under the name it was sent as, without folders. Only the first five items, in
        the message's order, are considered before any is left out; a considered file goes when it is
        active and the sender, checked first, and the reader may read it. `reader` None: the sender reads
        them itself. It returns none when the sender or the reader names no person or member agent.
        """

    def recipient_reads(self, email: str, items: Iterable) -> bool:
        """Whether the person may open every attachment of a message sent to them: each names an active
        record of the Workspace that the person may read.
        """


class FileReads:
    def __init__(self, files: Files, content: FileContent, access: FileAccess, max_size: Callable[[], int]):
        self.files = files
        self.stored = content
        self.access = access
        self.max_size = max_size

    # -- people and agents ----------------------------------------------------

    def list_files(self, reader, query):
        held = self.access.hold(reader)
        rows, total = self.files.page(held, query)
        return FilePage(rows, total, self.access.metadata(held, rows),
                        self.files.usage() if query.offset == 0 else None)

    def browse(self, reader, query):
        if query.include not in ("both", "files", "folders"):
            raise FileRejected("invalid", "include must be both, files or folders")
        if query.sort not in ("name", "recent", "size"):
            raise FileRejected("invalid", "sort must be name, recent or size")
        if query.order not in (None, "asc", "desc"):
            raise FileRejected("invalid", "order must be asc or desc")
        if query.type_group and query.type_group not in FILTER_GROUPS:
            raise FileRejected("invalid", f"type must be one of: {', '.join(FILTER_GROUPS)}")
        folder = normalize_folder_path(query.path) if query.path else None
        if query.path and folder is None:
            raise FileRejected("invalid", "Invalid path")
        held = self.access.hold(reader)
        records = self.files.under(held, folder)
        return _browse(records, folder, query, lambda page: self.access.metadata(held, page))

    def list_trash(self, reader):
        records = self.files.trashed()
        return trash_entries(records if isinstance(reader, MachineReader) else self.access.visible(reader, records))

    def locate(self, file_id, *, trashed=False, movable=False):
        """The caller's credentials are checked against the Workspace of the record
        found here, and read_file then decides on this same record. With `movable`, a
        folder's `.keep` record is not found: it is the folder, not a file to move."""
        file = self.files.by_id(file_id)
        if file is None or file.status not in readable_statuses(trashed):
            raise FileRejected("missing", "File not found")
        if movable and basename(file.filename) == KEEP_FILE:
            raise FileRejected("missing", "File not found")
        return file

    def read_file(self, reader, file, *, details=False):
        held = self.access.hold(reader)
        if not self.access.readable(held, file):
            raise FileRejected("forbidden", "No access to this file")
        return OpenedFile(file, self.stored, self.access.file_metadata(held, file) if details else None)

    def details(self, reader, file):
        """The reader's access metadata on a file a write returned: its owner, effective
        visibility and whether the reader may manage it."""
        return self.access.file_metadata(reader, file)

    def poster_owner(self, reader, credential):
        """Whose slot a video poster is made in: a signed-in person's, else the connection's the
        credential names (never the shared Workspace credential), else the Workspace's. The slot
        follows the verified credential, not a name a token holder may choose."""
        if isinstance(reader, PersonReader) and reader.email:
            return "user", self.access.user_id(reader.email)
        connection = self.access.connection(credential) if credential else None
        if connection:
            return "node", connection
        return "workspace", self.files.workspace_id()

    # -- bots -----------------------------------------------------------------

    def bot_reader(self, agent_name, owner_email):
        owner = (owner_email or "").strip().lower() or None
        return BotReader(self.access.hold(AgentReader(agent_name, owner)),
                         self.access.bot_shared(agent_name))

    def bot_may(self, bot, file, right):
        # A shared bot cannot use the access it inherits from its owner.
        fact = self.access.right(bot.reader, file, right)
        return fact.allowed and not (bot.shared and fact.inherited_from_owner)

    def _find(self, file_id, path):
        """The active file a file_id or path names, folder markers excluded."""
        record = None
        if file_id and file_id.strip():
            record = self.files.active(file_id.strip())
        elif path and path.strip("/ "):
            record = self.files.at_path(path.strip().strip("/"))
        if record is None or basename(record.filename) == KEEP_FILE:
            return None
        return record

    def _bot_find(self, bot, file_id, path):
        record = self._find(file_id, path)
        return record if record is not None and self.bot_may(bot, record, "read") else None

    def bot_read(self, bot, file_id, path):
        record = self._bot_find(bot, file_id, path)
        return OpenedFile(record, self.stored) if record is not None else None

    def bot_folder(self, folder):
        return (self.files.folder_named(folder) or folder) if folder else folder

    def bot_files(self, bot, folder):
        rows = self.files.bot_reach(bot.reader, "active", folder or None, True)
        return [r for r in rows if self.bot_may(bot, r, "read")]

    def bot_trash(self, bot):
        rows = self.files.bot_reach(bot.reader, "deleted", None, False)
        return trash_entries([r for r in rows if self.bot_may(bot, r, "read")])

    def post_attachments(self, agent_name, owner_email, wanted, room, reader_address):
        """The files a bot's post carries, each once, in the order asked for.

        Each is found by file_id or path with the bot's rights, as the bot reads
        a file: one it may not read is answered as one that is not there. The
        size limit holds, and every reader of the post must be able to open it.
        The bot's reader is settled only once the post asks for files.
        """
        if wanted is None:
            return []
        if not isinstance(wanted, list) or not all(isinstance(w, str) and w.strip() for w in wanted):
            raise FileRejected("invalid", "files is a list of file_ids or paths in Files.")
        bot = self.bot_reader(agent_name, owner_email)
        out = []
        for given in (w.strip() for w in wanted):
            record = self._bot_find(bot, given, None) or self._bot_find(bot, None, given)
            if record is None:
                raise FileRejected("missing", f'No file "{given}" in Files that you may read.')
            if any(file.id == record.id for file in out):
                continue
            limit = self.max_size()
            if (record.size or 0) > limit:
                raise FileRejected("invalid", f"{record.filename}: {too_large_message(limit)}")
            problem = self._unseen(bot, room, reader_address, record)
            if problem:
                raise FileRejected("forbidden", problem)
            out.append(record)
        return out

    def _unseen(self, bot, room, reader_address, record):
        """Why some who read the post could not open the file, or None.

        The web attaches only a file it uploads at that moment into the room,
        which therefore has the room's own readers; it has no rule for an older
        file seen by fewer people, so such a file is refused rather than shown to
        some readers as a broken attachment. `room` is None for a direct
        message, whose one reader is `reader_address` (the source it answers).
        """
        name = basename(record.filename)
        # The bot's own view of the file, without its owner's reach.
        alone = AgentReader(bot.reader.agent_name)
        if self.access.metadata(alone, [record])[record.id]["effective_visibility"] == "public":
            return None
        if room is None:
            person = self.access.participant(reader_address or "")
            if person is not None and self.access.readable(person, record):
                return None
            return f"{name} is not shared with the person you answer, so they could not open it."
        audience = self.access.room_audience(room)
        if audience.public:
            return (f"{name} is not public, and everyone in the team reads this room. Save it into this room "
                    "(workspace_upload_file in this room, visibility left out) or as public, and attach that.")
        unseen = [p for p in audience.readers if not self.access.readable(p, record)]
        if not unseen:
            return None
        return (f"{name} is seen by fewer people than this room: {len(unseen)} of its people could not open it. "
                "Save it into this room (workspace_upload_file in this room, visibility left out) and attach that.")

    # -- files a message carries ----------------------------------------------

    def attached_items(self, items, earlier):
        """The message's attachment entries, or those of the sender's own message
        with files just before it in the same thread.

        `earlier(window_ms)` gives the attachment entries of the sender's messages
        in that window, newest first; None when the message cannot be placed.
        A person sends a photo, then "@pixa what is in it?".
        """
        if items or earlier is None:
            return items
        return next((found for found in earlier(EARLIER_ATTACHMENTS_MS) if found), [])

    def attached_files(self, sender, reader, items):
        """Each attached file both the sender and the reader may read, at most
        MAX_ATTACHED_FILES, under the name it was sent as, without folders.

        `reader` None: the sender reads them itself.
        """
        if not items:
            return []
        source = self.access.participant(sender or "")
        target = self.access.participant(reader) if reader else source
        if source is None or target is None:
            return []
        source = self.access.hold(source)
        target = source if not reader else self.access.hold(target)
        found = []
        for item in items[:MAX_ATTACHED_FILES]:
            record = self.files.active(str(item["fileId"]))
            if (record is not None and self.access.readable(source, record)
                    and (target is source or self.access.readable(target, record))):
                given = item.get("filename") if isinstance(item.get("filename"), str) else ""
                found.append(AttachedFile(record, self.stored, basename(given or record.filename)[:255]))
        return found

    def recipient_reads(self, email, items):
        """Whether the person may open every attachment of a message sent to them."""
        person = self.access.hold(self.access.person(email))
        for item in items:
            file_id = (item.get("fileId") or item.get("file_id")) if isinstance(item, dict) else None
            record = self.files.get(file_id) if file_id else None
            if record is None or record.status != "active" or not self.access.readable(person, record):
                return False
        return True


def _browse(records, folder, query, metadata_for) -> Browse:
    """What is inside one folder: its subfolders and its files, with their counts.

    The subtree is fetched whole and walked here. Folder counts need every
    descendant record anyway, and type classification can't be expressed in
    SQL. `.keep` placeholders keep empty folders alive and never count as files.
    Paging applies to files only; folders come back whole.
    """
    prefix = f"{folder}/" if folder else ""
    needle = query.q.lower() if query.q else None
    want_files = query.include in ("both", "files")
    want_folders = query.include in ("both", "folders")

    direct_counts: dict[str, int] = {}    # relative folder -> files sitting in it
    total_counts: dict[str, int] = {}     # relative folder -> files in its subtree
    child_folders: dict[str, set[str]] = {}
    type_counts: dict[str, int] = {}
    matched: list[BrowsedFile] = []

    for record in records:
        relative = record.filename[len(prefix):] if prefix else record.filename
        is_keep = basename(relative) == KEEP_FILE
        rel_folder = dirname(relative)

        if want_folders and rel_folder:
            segments = rel_folder.split("/")
            for i in range(len(segments)):
                ancestor = "/".join(segments[: i + 1])
                direct_counts.setdefault(ancestor, 0)
                total_counts.setdefault(ancestor, 0)
                child_folders.setdefault(ancestor, set())
                if i > 0:
                    child_folders["/".join(segments[:i])].add(ancestor)
                if not is_keep:
                    total_counts[ancestor] += 1
            if not is_keep:
                direct_counts[rel_folder] += 1

        if not want_files or is_keep:
            continue
        if not query.recursive and rel_folder:
            continue
        if needle and needle not in relative.lower():
            continue

        browsed = BrowsedFile(record, relative)
        type_counts[browsed.group] = type_counts.get(browsed.group, 0) + 1

        if query.type_group and browsed.group != query.type_group:
            continue
        matched.append(browsed)

    descending = (query.order == "desc") if query.order else query.sort in ("recent", "size")
    if query.sort == "size":
        matched.sort(key=lambda m: m.file.size or 0, reverse=descending)
    elif query.sort == "recent":
        matched.sort(key=lambda m: m.file.created_at.timestamp() if m.file.created_at else 0.0, reverse=descending)
    else:
        matched.sort(key=lambda m: m.relative.lower(), reverse=descending)

    page = matched[query.offset:query.offset + query.limit]

    # Folders are matched by their own name, not by what's inside them: a
    # search for "report" should surface a folder called reports, not every
    # folder that happens to hold a report.
    folders = []
    for relative_path in sorted(direct_counts):
        if not query.recursive and "/" in relative_path:
            continue
        if needle and needle not in basename(relative_path).lower():
            continue
        folders.append(BrowsedFolder(
            base=folder or "",
            relative_path=relative_path,
            file_count=direct_counts[relative_path],
            folder_count=len(child_folders.get(relative_path, ())),
            total_count=total_counts[relative_path],
        ))

    return Browse(folder or "", query.recursive, folders, page, metadata_for([m.file for m in page]),
                  len(matched), type_counts)
