"""Exercise the Files read decisions through the driving operations with memory ports."""

from dataclasses import dataclass, field
from datetime import datetime
import pytest
from app.business.files import (
    MAX_ATTACHED_FILES, AgentReader, BrowsedFile, FileQuery, FileReads, FileRejected, MachineReader, OpenedFile,
    PersonReader, RightFact, RoomAudience, StorageUsage, reader_of,
)


@dataclass
class File:
    id: str
    filename: str = ""
    visibility: str = "private"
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


@dataclass(frozen=True, eq=False)
class Held:
    """What MemoryAccess.hold gives: a reader with its own identity, as the access model's Principal has."""

    reader: object

    @property
    def agent_name(self):
        return getattr(self.reader, "agent_name", None)


def name_of(reader) -> str:
    reader = reader.reader if isinstance(reader, Held) else reader
    return getattr(reader, "email", None) or reader.agent_name


class MemoryFiles:
    def __init__(self, calls, *files):
        self.records = {f.id: f for f in files}
        self.calls = calls

    def by_id(self, file_id):
        return self.records.get(file_id)

    def get(self, file_id):
        found = self.records.get(file_id)
        return found if found is not None and found.workspace_id == "w1" else None

    def active(self, file_id):
        found = self.get(file_id)
        return found if found is not None and found.status == "active" else None

    def at_path(self, path):
        return next((f for f in self.records.values() if f.filename == path and f.status == "active"), None)

    def page(self, reader, query):
        self.calls.append(("page", reader))
        rows = [f for f in self.records.values() if f.status == query.status]
        return rows[query.offset:query.offset + query.limit], len(rows)

    def under(self, reader, folder):
        self.calls.append(("under", reader))
        return [f for f in self.records.values() if f.status == "active"]

    def trashed(self):
        return [f for f in self.records.values() if f.status == "deleted"]

    def bot_reach(self, bot, status, folder, by_name):
        self.calls.append(("reach", bot))
        rows = [f for f in self.records.values() if f.status == status]
        return sorted(rows, key=lambda f: (f.filename, f.id) if by_name else (f.id,))

    def usage(self):
        return StorageUsage(7, 0)


class MemoryContent:
    def load(self, file):
        return f"bytes of {file.id}".encode()

    def open(self, file, span):
        return ("handle", file.id, span)


@dataclass
class MemoryAccess:
    calls: list
    reads: dict = field(default_factory=dict)       # reader name -> file ids it reads
    rights: dict = field(default_factory=dict)      # (reader name, file id, right) -> RightFact
    shared: set = field(default_factory=set)        # bots other people may call
    members: dict = field(default_factory=dict)     # address -> FileReader
    audience: RoomAudience = RoomAudience(True)

    def hold(self, reader):
        held = Held(reader)
        self.calls.append(("hold", held))
        return held

    def readable(self, reader, file):
        self.calls.append(("readable", reader, file.id))
        return file.visibility == "public" or file.id in self.reads.get(name_of(reader), ())

    def visible(self, reader, files):
        return [f for f in files if self.readable(reader, f)]

    def right(self, reader, file, right):
        self.calls.append(("right", reader, file.id))
        return self.rights.get((name_of(reader), file.id, right), RightFact(False, False))

    def metadata(self, reader, files):
        self.calls.append(("metadata", reader, [f.id for f in files]))
        return {f.id: {"effective_visibility": f.visibility} for f in files}

    def file_metadata(self, reader, file):
        self.calls.append(("file_metadata", reader, file.id))
        return {"visibility": file.visibility, "effective_visibility": file.visibility}

    def bot_shared(self, agent_name):
        self.calls.append(("shared", agent_name))
        return agent_name in self.shared

    def participant(self, address):
        return self.members.get(address)

    def person(self, email):
        return PersonReader(email, "member")

    def room_audience(self, room):
        return self.audience


@pytest.fixture
def calls():
    return []


def reads(calls, *files, **access):
    access = MemoryAccess(calls, **access)
    return FileReads(MemoryFiles(calls, *files), MemoryContent(), access, lambda: 100), access


def held_in(calls, op):
    return [c[1] for c in calls if c[0] == op]


def test_a_bot_holds_one_reader_for_its_whole_call(calls):
    files, _ = reads(calls, File("a"), File("b"), File("c", status="deleted"),
                     rights={("bot", "a", "read"): RightFact(True, False), ("bot", "c", "read"): RightFact(True, False)})

    bot = files.bot_reader("bot", " Owner@Test ")
    listed = files.bot_files(bot, "")
    trash = files.bot_trash(bot)

    assert bot.reader.reader == AgentReader("bot", "owner@test")
    assert [f.id for f in listed] == ["a"]
    assert [e["trash_id"] for e in trash] == ["c"]
    assert held_in(calls, "hold") == [bot.reader]
    assert held_in(calls, "reach") == [bot.reader, bot.reader]
    assert held_in(calls, "right") == [bot.reader] * 3
