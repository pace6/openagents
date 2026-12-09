"""Memory ports for Files operations used by the unit and Boundary suites."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import BytesIO
from urllib.parse import urlsplit

from app.business.file_publications import TicketGrant, UrlParts
from app.business.file_writes import NewFile
from app.business.files import AgentReader, FileRejected, MachineReader, PersonReader, RightFact, RoomAudience, StorageUsage
from tests.unit.shared_facts import MemoryRooms as SharedMemoryRooms


@dataclass
class File:
    id: str
    filename: str = ""
    visibility: str | None = "private"
    status: str = "active"
    workspace_id: str = "w1"
    content_type: str | None = "text/plain"
    size: int | None = 3
    storage_key: str = ""
    uploaded_by: str | None = None
    owner: str | None = None
    channel_name: str | None = None
    created_at: datetime | None = None
    trash_id: str | None = None
    trash_path: str | None = None
    deleted_at: datetime | None = None

    def __post_init__(self):
        self.filename = self.filename or f"{self.id}.txt"
        self.storage_key = self.storage_key or f"key-{self.id}"


@dataclass(frozen=True)
class Held:
    """A held reader; two holds of the same reader are equal, so a test can name who may see a room."""

    reader: object

    @property
    def agent_name(self):
        return getattr(self.reader, "agent_name", None)

    @property
    def machine(self):
        return isinstance(self.reader, MachineReader)


def name_of(reader) -> str:
    reader = reader.reader if isinstance(reader, Held) else reader
    return getattr(reader, "email", None) or getattr(reader, "agent_name", None)


class MemoryWork:
    def __init__(self, log):
        self.log = log

    def open(self):
        pass

    def write(self):
        self.log.append("write")

    def commit(self):
        self.log.append("commit")

    def rollback(self):
        self.log.append("rollback")

    def after_commit(self, effect):
        pass


class MemoryRecords:
    def __init__(self, log, *files, workspace="w1", access=None):
        self.log = log
        self.records = {file.id: file for file in files}
        self.workspace = workspace
        self.access = access or MemoryAccess(log)
        self.replace_ok = True

    def workspace_id(self):
        return self.workspace

    def by_id(self, file_id):
        self.log.append(("by_id", file_id))
        return self.records.get(file_id)

    def lock(self, file_id):
        self.log.append(("lock", file_id))
        return self.records.get(file_id)

    def get(self, file_id):
        found = self.records.get(file_id)
        return found if found is not None and found.workspace_id == self.workspace else None

    def active(self, file_id):
        found = self.get(file_id)
        return found if found is not None and found.status == "active" else None

    def _rows(self, status):
        return (file for file in self.records.values()
                if file.workspace_id == self.workspace and file.status == status)

    def page(self, reader, query):
        self.log.append(("page", reader))
        rows = [
            file for file in self._rows(query.status)
            if (not query.channel_name or file.channel_name == query.channel_name)
            and (not query.uploaded_by or file.uploaded_by == query.uploaded_by)
            and self.access.can_read(reader, file)
        ]
        rows.sort(key=lambda file: file.created_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        return rows[query.offset:query.offset + query.limit], len(rows)

    def under(self, reader, folder):
        self.log.append(("under", reader))
        return [file for file in self._rows("active")
                if (not folder or file.filename.startswith(f"{folder}/")) and self.access.can_read(reader, file)]

    def trashed(self):
        return list(self._rows("deleted"))

    def bot_reach(self, bot, status, folder, by_name):
        self.log.append(("reach", bot))
        rows = [
            file for file in self._rows(status)
            if (not folder or file.filename.startswith(f"{folder}/")) and self.access.can_reach(bot, file)
        ]
        return sorted(rows, key=lambda file: (file.filename, file.id) if by_name else (file.id,))

    def usage(self):
        return StorageUsage(sum(file.size or 0 for file in self._rows("active")),
                            sum(file.size or 0 for file in self._rows("deleted")))

    def in_folder(self, path):
        return [file for file in self._rows("active") if file.filename.startswith(f"{path}/")]

    def folder_named(self, path):
        if not path:
            return None
        if self.in_folder(path):
            return path
        return next((file.filename[:len(path)] for file in self._rows("active")
                     if file.filename.lower().startswith(f"{path.lower()}/")), None)

    def at(self, path):
        return [file for file in self._rows("active") if file.filename == path]

    def at_path(self, path):
        return next((file for file in self._rows("active") if file.filename == path), None)

    def active_names(self):
        return {file.filename for file in self._rows("active")}

    def add(self, new: NewFile, *, flush):
        self.log.append(("add", new.filename, flush))
        record = File(new.id, new.filename, workspace_id=self.workspace, visibility=new.visibility,
                      content_type=new.content_type, size=new.size, storage_key=new.storage_key,
                      uploaded_by=new.uploaded_by, owner=new.owner, channel_name=new.channel_name)
        self.records[record.id] = record
        return record

    def save(self, file):
        self.log.append(("save", file.id))

    def remove(self, file):
        self.log.append(("remove", file.id))
        del self.records[file.id]

    def replace_content(self, file, old_key, new_key, size):
        self.log.append(("replace", file.id))
        current = self.active(file.id)
        if not self.replace_ok or current is None or current.storage_key != old_key or current.filename != file.filename:
            return False
        current.storage_key, current.size = new_key, size
        return True

    def make_public(self, file):
        file.visibility = "public"

class MemoryContent:
    def __init__(self, log, stored=None):
        self.log = log
        self.stored = dict(stored or {})
        self.refuse_store = None
        self.failing_drops = set()
        self.during_drop = None
        self.poster_result = None

    async def store(self, workspace_id, file_id, name, data):
        self.log.append(("store", name))
        if self.refuse_store:
            raise ValueError(self.refuse_store)
        key = f"{workspace_id}/{file_id}/{name}"
        self.stored[key] = data
        return key

    def store_now(self, workspace_id, file_id, name, data):
        self.log.append(("store_now", name))
        if self.refuse_store:
            raise ValueError(self.refuse_store)
        key = f"{workspace_id}/{file_id}/{name}"
        self.stored[key] = data
        return key

    async def read_key(self, key):
        if key not in self.stored:
            raise FileNotFoundError(key)
        return self.stored[key]

    async def drop(self, key):
        self.log.append(("drop", key))
        if key in self.failing_drops:
            raise OSError("gone")
        self.stored.pop(key, None)


    def load(self, file):
        self.log.append(("load", file.id))
        if file.storage_key not in self.stored:
            raise FileNotFoundError(file.storage_key)
        return self.stored[file.storage_key]

    def open(self, file, span):
        self.log.append(("open", file.id, span))
        if file.storage_key not in self.stored:
            raise FileNotFoundError(file.storage_key)
        data = self.stored[file.storage_key]
        if span is not None:
            start, end = span
            data = data[start:end + 1]
        return BytesIO(data)

    def drop_now(self, key):
        self.log.append(("drop_now", key))
        if self.during_drop:
            self.during_drop(key)
        if key in self.failing_drops:
            raise OSError("gone")
        self.stored.pop(key, None)

    def poster(self, file_id, key, size, requester):
        self.log.append(("poster", file_id, key, size, requester))
        return self.poster_result


@dataclass
class MemoryAccess:
    log: list
    reads: dict = field(default_factory=dict)
    acts: dict = field(default_factory=dict)
    manages: dict = field(default_factory=dict)
    rights: dict = field(default_factory=dict)
    inherited: set = field(default_factory=set)
    roles: dict = field(default_factory=dict)
    shared: set = field(default_factory=set)
    members: dict = field(default_factory=dict)
    audience: RoomAudience = RoomAudience(True)
    protected: bool = True
    credentials: dict = field(default_factory=lambda: {"member-token": "member"})
    user_ids: dict = field(default_factory=dict)
    connections: dict = field(default_factory=dict)

    def hold(self, reader):
        held = Held(reader)
        self.log.append(("hold", held))
        return held

    def can_read(self, reader, file):
        identity = reader.reader if isinstance(reader, Held) else reader
        name = name_of(identity)
        fact = self.rights.get((name, file.id, "read"))
        if fact is not None:
            return fact.allowed
        return (isinstance(identity, MachineReader) or file.visibility == "public"
                or file.id in self.reads.get(name, ())
                or (file.visibility == "team" and isinstance(identity, PersonReader) and identity.role is not None)
                or (isinstance(identity, PersonReader) and file.owner == f"human:{name}"))

    def can_reach(self, bot, file):
        owner = getattr(bot.reader, "owner_email", None)
        return self.can_read(bot, file) or bool(owner and self.can_read(self.person(owner), file))

    def readable(self, reader, file):
        self.log.append(("readable", reader, file.id))
        return self.can_read(reader, file)

    def visible(self, reader, files):
        return [file for file in files if self.readable(reader, file)]

    def right(self, reader, file, right):
        self.log.append(("right", reader, file.id))
        key = (name_of(reader), file.id, right)
        if key in self.rights:
            return self.rights[key]
        identity = reader.reader if isinstance(reader, Held) else reader
        allowed = self.can_read(reader, file) if right == "read" else (
            isinstance(identity, MachineReader) or file.id in self.acts.get(name_of(reader), ()))
        return RightFact(allowed, key in self.inherited)

    def manageable(self, reader, file):
        self.log.append(("manageable", file.id))
        return self._can_manage(reader, file)

    def _can_manage(self, reader, file):
        identity = reader.reader if isinstance(reader, Held) else reader
        return (isinstance(identity, MachineReader)
                or file.id in self.manages.get(name_of(reader), ())
                or (isinstance(identity, PersonReader) and file.owner == f"human:{identity.email}"))

    def metadata(self, reader, files):
        self.log.append(("metadata", reader, [file.id for file in files]))
        return {file.id: self._metadata(reader, file) for file in files}

    def file_metadata(self, reader, file):
        self.log.append(("file_metadata", reader, file.id))
        return self._metadata(reader, file)

    def _metadata(self, reader, file):
        owner_label = file.owner
        if owner_label and owner_label.startswith("human:"):
            owner_label = owner_label.removeprefix("human:")
        elif owner_label and owner_label.startswith("openagents:"):
            owner_label = "@" + owner_label.removeprefix("openagents:")
        return {"owner": file.owner, "owner_label": owner_label, "visibility": file.visibility,
                "effective_visibility": file.visibility or "public", "can_manage": self._can_manage(reader, file)}

    def bot_shared(self, agent_name):
        self.log.append(("shared", agent_name))
        return agent_name in self.shared

    def participant(self, address):
        return self.members.get(address)

    def person(self, email):
        return PersonReader(email, self.roles.get(email))

    def user_id(self, email):
        return self.user_ids[email]

    def connection(self, credential):
        return self.connections.get(credential)

    def room_audience(self, room):
        return self.audience

    def credential_holds(self, credential, role):
        # As the Access rule: in a protected Workspace only the test member token holds a role,
        # and a request with no credential holds none. An open Workspace (no shared credential,
        # no required login) lets every request through, with or without a credential.
        self.log.append(("holds", role))
        if not self.protected:
            return True
        held = self.credentials.get(credential.authorization or credential.token)
        return held in ("member", "admin", "owner") or (held == "viewer" and role == "viewer")

class MemoryLinks:
    def __init__(self, log):
        self.log = log

    def revoke(self, file_ids):
        self.log.append(("revoke", list(file_ids)))

    def move(self, old_ids, new_id):
        if old_ids:
            self.log.append(("links_move", list(old_ids), new_id))


class MemoryPlacement:
    def __init__(self, log, folder="people/alice@test/2026-12-08"):
        self.log = log
        self.default = folder

    def folder(self, reader, room, dm_with):
        self.log.append(("placement", room, dm_with))
        return self.default

    def free_path(self, folder, name):
        return f"{folder}/{name}"


@dataclass(frozen=True)
class Note:
    bot: str
    owner: str


class MemoryNotes:
    def __init__(self, log, notes=None, gone=False):
        self.log = log
        self.notes = notes or {}
        self.gone = gone

    def is_note_room(self, room):
        return bool(room) and room.startswith("note-")

    def room(self, room, agent_name):
        if not self.is_note_room(room):
            return None
        note = self.notes.get(room)
        if note is None or note.bot != agent_name:
            raise FileRejected("gone", "Room no longer exists")
        return note

    def owner(self, room):
        note = self.notes.get(room)
        return note.owner if note else None

    async def commit(self, note, storage_key):
        self.log.append(("note_commit", storage_key))
        if self.gone:
            raise FileRejected("gone", "Room no longer exists")


class MemoryDownloads:
    def __init__(self, log, answer=(b"downloaded", "image/png", "pic.png")):
        self.log = log
        self.answer = answer

    async def fetch(self, url):
        self.log.append(("fetch", url))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class MemoryEvents:
    def __init__(self, log, allowed=True):
        self.log = log
        self.allowed = allowed

    def stage(self, credential, change):
        self.log.append(("stage", change.type, credential))
        return self.allowed


class MemoryRooms(SharedMemoryRooms):
    """The shared room fake, recording each lookup, and the one-to-one chats that hold a message."""

    def __init__(self, log, rooms=(), chats=()):
        super().__init__(rooms)
        self.log = log
        self.chats = set(chats)

    def room(self, name, *, lock=False):
        self.log.append(("room", name))
        return super().room(name, lock=lock)

    def chat_has_message(self, first, second):
        self.log.append(("chat", first, second))
        return (first, second) in self.chats


class MemoryTickets:
    def __init__(self, log, grants=None, open_workspaces=("w1",), roles=None, members=None, readable=(), access=None):
        self.log = log
        self.grants = dict(grants or {})
        self.open_workspaces = set(open_workspaces)
        self.roles = dict(roles or {})
        self.members = dict(members or {})
        self.readable_ids = set(readable)
        self.readers = []
        self.access = access
        self.number = 0

    def issue(self, reader, record, seconds):
        self.log.append(("issue", record.id, seconds))
        identity = reader.reader
        self.grants = {token: grant for token, grant in self.grants.items() if not grant.expired}
        self.number += 1
        token = f"ticket-{self.number}"
        if isinstance(identity, AgentReader):
            grant = TicketGrant(record.id, record.storage_key, False, "agent", None, identity.agent_name)
        elif isinstance(identity, PersonReader):
            grant = TicketGrant(record.id, record.storage_key, False, "human", identity.email, None)
        else:
            grant = TicketGrant(record.id, record.storage_key, False, "machine", None, identity.agent_name)
        self.grants[token] = grant
        return token

    def grant(self, token):
        self.log.append(("grant", token))
        return self.grants.get(token)

    def workspace_open(self, workspace_id):
        return workspace_id in self.open_workspaces

    def role(self, workspace_id, email):
        return self.roles.get(email)

    def agent_owner(self, workspace_id, agent_name):
        return (agent_name in self.members, self.members.get(agent_name))

    def readable(self, workspace_id, reader, record):
        self.readers.append(reader)
        if self.access:
            return self.access.can_read(reader, record)
        return record.id in self.readable_ids


def split(url):
    """The UrlSplitter double: the standard library's reading of a URL."""
    parts = urlsplit(url)
    parts.port
    return UrlParts(parts.scheme, parts.hostname or "", bool(parts.username or parts.password))
