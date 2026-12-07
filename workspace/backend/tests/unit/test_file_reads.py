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


ALICE = PersonReader("alice@test", "member")
BOB = PersonReader("bob@test", "member")
MACHINE = MachineReader()


@pytest.fixture
def calls():
    return []


def reads(calls, *files, **access):
    access = MemoryAccess(calls, **access)
    return FileReads(MemoryFiles(calls, *files), MemoryContent(), access, lambda: 100), access


def held_in(calls, op):
    return [c[1] for c in calls if c[0] == op]


# -- visibility metadata -------------------------------------------------------

def test_a_page_carries_the_access_metadata_of_its_rows_for_the_reader_it_was_read_for(calls):
    files, _ = reads(calls, File("a", visibility="public"), File("b", visibility="team"))

    page = files.list_files(ALICE, FileQuery(limit=1))

    assert [f.id for f in page.files] == ["a"]
    assert page.total == 2
    assert page.metadata == {"a": {"effective_visibility": "public"}}
    assert page.storage == StorageUsage(7, 0)
    (held,) = held_in(calls, "hold")
    assert held_in(calls, "page") == [held]
    assert held_in(calls, "metadata") == [held]


def test_a_later_page_does_not_report_storage(calls):
    files, _ = reads(calls, File("a"))

    assert files.list_files(ALICE, FileQuery(offset=1)).storage is None


def test_a_browse_asks_metadata_only_for_the_files_on_its_page(calls):
    files, _ = reads(calls, File("a", filename="docs/a.txt"), File("b", filename="b.txt"),
                     File("c", filename="c.txt"))

    from app.business.files import BrowseQuery
    browsed = files.browse(ALICE, BrowseQuery(limit=1))

    assert [f.file.id for f in browsed.files] == ["b"]
    assert [f.name for f in browsed.folders] == ["docs"]
    (held,) = held_in(calls, "hold")
    assert held_in(calls, "under") == [held]
    assert ("metadata", held, ["b"]) in calls


def test_the_trash_shows_a_machine_every_entry_and_a_person_the_ones_they_read(calls):
    files, _ = reads(calls, File("a", status="deleted"), File("b", status="deleted"), reads={"alice@test": {"b"}})

    assert {e["trash_id"] for e in files.list_trash(MACHINE)} == {"a", "b"}
    assert [e["trash_id"] for e in files.list_trash(ALICE)] == ["b"]


# -- one file ------------------------------------------------------------------

def test_locate_finds_a_record_in_any_workspace_in_a_state_the_read_opens(calls):
    files, _ = reads(calls, File("a", workspace_id="w2"), File("t", status="deleted"), File("p", status="purging"))

    assert files.locate("a").workspace_id == "w2"
    assert files.locate("t", trashed=True).id == "t"
    for file_id, trashed in (("t", False), ("p", True), ("missing", True)):
        with pytest.raises(FileRejected) as refused:
            files.locate(file_id, trashed=trashed)
        assert (refused.value.reason, refused.value.message) == ("missing", "File not found")


def test_read_file_decides_on_the_located_record_and_opens_its_bytes(calls):
    files, _ = reads(calls, File("a"), reads={"alice@test": {"a"}})
    located = files.locate("a")
    files.files.records["a"] = File("a", status="deleted", visibility="public")

    opened = files.read_file(ALICE, located)

    assert isinstance(opened, OpenedFile)
    assert opened.file is located
    assert opened.metadata is None
    assert opened.load() == b"bytes of a"
    assert opened.open((0, 1)) == ("handle", "a", (0, 1))


def test_read_file_refuses_a_reader_who_may_not_read_it(calls):
    files, _ = reads(calls, File("a"))

    with pytest.raises(FileRejected) as refused:
        files.read_file(BOB, files.locate("a"))

    assert (refused.value.reason, refused.value.message) == ("forbidden", "No access to this file")
    assert not held_in(calls, "file_metadata")


def test_read_file_with_details_gives_the_metadata_for_the_reader_that_decided(calls):
    files, _ = reads(calls, File("a", visibility="public"))

    opened = files.read_file(ALICE, files.locate("a"), details=True)

    assert opened.metadata == {"visibility": "public", "effective_visibility": "public"}
    (held,) = held_in(calls, "hold")
    assert [c[1] for c in calls if c[0] in ("readable", "file_metadata")] == [held, held]


# -- bot rights ----------------------------------------------------------------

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


def test_a_shared_bot_cannot_use_what_it_inherits_from_its_owner(calls):
    inherited = {("bot", "a", "read"): RightFact(True, True), ("bot", "b", "read"): RightFact(True, False)}
    files, _ = reads(calls, File("a"), File("b"), rights=inherited, shared={"bot"})
    own, _ = reads([], File("a"), File("b"), rights=inherited)

    shared_bot, private_bot = files.bot_reader("bot", "o@test"), own.bot_reader("bot", "o@test")

    assert shared_bot.shared and not private_bot.shared
    assert [files.bot_may(shared_bot, files.files.records[i], "read") for i in "ab"] == [False, True]
    assert [own.bot_may(private_bot, own.files.records[i], "read") for i in "ab"] == [True, True]
    assert not files.bot_may(shared_bot, files.files.records["b"], "write")


def test_a_bot_read_opens_a_file_it_may_read_by_id_or_path_and_no_folder_marker(calls):
    files, _ = reads(calls, File("a", filename="docs/a.txt"), File("k", filename="docs/.keep"),
                     File("x", filename="x.txt"),
                     rights={("bot", i, "read"): RightFact(True, False) for i in ("a", "k")})
    bot = files.bot_reader("bot", None)

    by_id = files.bot_read(bot, " a ", None)
    by_path = files.bot_read(bot, None, "/docs/a.txt/")

    assert isinstance(by_id, OpenedFile) and by_id.load() == b"bytes of a"
    assert by_path.file.id == "a"
    assert files.bot_read(bot, "k", None) is None
    assert files.bot_read(bot, "x", None) is None
    assert files.bot_read(bot, None, None) is None


def test_a_bot_post_finds_its_files_with_the_bots_rights_and_refuses_one_it_may_not_read(calls):
    files, _ = reads(calls, File("a", visibility="public"), File("x"),
                     rights={("bot", "a", "read"): RightFact(True, False)})

    posted = files.post_attachments("bot", None, ["a", "a.txt"], room=object(), reader_address=None)

    assert [file.id for file in posted] == ["a"]
    with pytest.raises(FileRejected) as refused:
        files.post_attachments("bot", None, ["x"], room=object(), reader_address=None)
    assert refused.value.reason == "missing"


def test_a_bot_post_without_files_or_with_malformed_files_settles_no_reader(calls):
    files, _ = reads(calls, File("a", visibility="public"))

    assert files.post_attachments("bot", None, None, room=object(), reader_address=None) == []
    for wanted in ("a", ["a", " "], [7]):
        with pytest.raises(FileRejected) as refused:
            files.post_attachments("bot", None, wanted, room=object(), reader_address=None)
        assert refused.value.reason == "invalid"
    assert calls == []


# -- files a message carries ---------------------------------------------------

SENDER, READER = "human:alice@test", "openagents:helper"


def carried(calls, files, readable_by_sender, readable_by_reader=None):
    members = {SENDER: ALICE, READER: AgentReader("helper", "alice@test")}
    grants = {"alice@test": set(readable_by_sender), "helper": set(readable_by_reader or ())}
    return reads(calls, *files, reads=grants, members=members)


def items(*ids):
    return [{"fileId": i, "filename": f"sent-{i}.txt"} for i in ids]


def test_only_the_first_five_items_are_considered_before_any_is_dropped(calls):
    ids = [f"f{n}" for n in range(MAX_ATTACHED_FILES + 1)]
    files, _ = carried(calls, [File(i) for i in ids], readable_by_sender=set(ids) - {"f1"})

    found = files.attached_files(SENDER, None, items(*ids))

    assert [f.file.id for f in found] == ["f0", "f2", "f3", "f4"]
    assert "f5" not in [c[2] for c in calls if c[0] == "readable"]


def test_attached_files_keep_the_messages_order_and_the_names_they_were_sent_as(calls):
    files, _ = carried(calls, [File("b"), File("a"), File("c", status="deleted")], readable_by_sender={"a", "b", "c"})
    sent = [{"fileId": "b", "filename": "folder/Photo.png"}, {"fileId": "c"}, {"fileId": "a", "filename": 7}]

    found = files.attached_files(SENDER, None, sent)

    assert [(f.file.id, f.name) for f in found] == [("b", "Photo.png"), ("a", "a.txt")]
    assert found[0].load() == b"bytes of b"


def test_the_sender_is_checked_before_the_reader_and_both_must_read_the_file(calls):
    files, _ = carried(calls, [File("a"), File("b"), File("c")], readable_by_sender={"a", "b"},
                       readable_by_reader={"b", "c"})

    found = files.attached_files(SENDER, READER, items("a", "b", "c"))

    assert [f.file.id for f in found] == ["b"]
    checks = [(name_of(c[1]), c[2]) for c in calls if c[0] == "readable"]
    assert checks == [("alice@test", "a"), ("helper", "a"), ("alice@test", "b"), ("helper", "b"),
                      ("alice@test", "c")]


def test_without_a_reader_the_sender_reads_them_itself_with_one_held_reader(calls):
    files, _ = carried(calls, [File("a"), File("b")], readable_by_sender={"a", "b"})

    files.attached_files(SENDER, None, items("a", "b"))

    (held,) = held_in(calls, "hold")
    assert [c[1] for c in calls if c[0] == "readable"] == [held, held]


def test_no_files_go_with_a_message_from_or_to_someone_not_in_the_team(calls):
    files, _ = carried(calls, [File("a", visibility="public")], readable_by_sender={"a"})

    assert files.attached_files("human:stranger@test", None, items("a")) == []
    assert files.attached_files(SENDER, "openagents:nobody", items("a")) == []
    assert files.attached_files(SENDER, None, []) == []


def test_a_message_without_files_takes_the_senders_newest_earlier_files(calls):
    files, _ = reads(calls)
    asked = []

    def earlier(window_ms):
        asked.append(window_ms)
        return iter([[], items("new"), items("old")])

    assert files.attached_items(items("own"), earlier) == items("own")
    assert files.attached_items([], earlier) == items("new")
    assert files.attached_items([], None) == []
    assert asked == [15 * 60 * 1000]


def test_a_recipient_reads_a_message_only_when_they_may_open_every_attachment(calls):
    files, _ = reads(calls, File("a"), File("b"), File("t", status="deleted"), reads={"bob@test": {"a", "t"}})

    assert files.recipient_reads("bob@test", [{"fileId": "a"}, {"file_id": "a"}])
    assert not files.recipient_reads("bob@test", [{"fileId": "a"}, {"fileId": "b"}])
    assert not files.recipient_reads("bob@test", [{"fileId": "t"}])
    assert not files.recipient_reads("bob@test", ["a"])


# -- the types ---------------------------------------------------------------

def test_each_reader_case_holds_only_its_own_facts():
    assert reader_of("human", email="a@test", role="member") == PersonReader("a@test", "member")
    assert reader_of("human") == PersonReader()
    assert reader_of("agent", agent_name="bot", owner_email="o@test") == AgentReader("bot", "o@test")
    assert reader_of("machine") == MachineReader()
    assert reader_of("machine", agent_name="legacy") == MachineReader("legacy")
    for kind, facts in (("agent", {}), ("agent", {"agent_name": ""}), ("agent", {"agent_name": "bot", "role": "member"}),
                        ("machine", {"role": "owner"}), ("machine", {"email": "a@test"}),
                        ("human", {"agent_name": "bot"}), ("human", {"owner_email": "o@test"}),
                        ("human", {"role": "admin"}), ("human", {"email": "   ", "role": "admin"}), ("robot", {})):
        with pytest.raises(ValueError):
            reader_of(kind, **facts)
    with pytest.raises(ValueError):
        AgentReader("")
    for email in (None, "", "   "):
        with pytest.raises(ValueError):
            PersonReader(email, "admin")


def test_a_browsed_files_kind_and_group_follow_the_file(calls):
    files, _ = reads(calls, File("p", filename="p.png", content_type="image/png"),
                     File("d", filename="d.md", content_type="text/markdown"))

    from app.business.file_types import KIND_GROUPS, kind_for
    from app.business.files import BrowseQuery
    browsed = files.browse(ALICE, BrowseQuery())

    assert {f.file.id: (f.kind, f.group) for f in browsed.files} == {
        f.file.id: (kind_for(f.file.filename, f.file.content_type),
                    KIND_GROUPS[kind_for(f.file.filename, f.file.content_type)]) for f in browsed.files}
    assert set(BrowsedFile.__dataclass_fields__) == {"file", "relative"}


def test_a_browsed_folders_name_depth_and_path_follow_its_base_and_relative_path(calls):
    files, _ = reads(calls, File("a", filename="Plans/2026/q1/a.md"), File("b", filename="Top/b.md"))

    from app.business.files import BrowsedFolder, BrowseQuery
    browsed = files.browse(ALICE, BrowseQuery(path="Plans", recursive=True))
    at_root = files.browse(ALICE, BrowseQuery())

    assert [(f.name, f.path, f.relative_path, f.depth) for f in browsed.folders] == [
        ("2026", "Plans/2026", "2026", 0), ("q1", "Plans/2026/q1", "2026/q1", 1)]
    assert [(f.name, f.path, f.relative_path, f.depth) for f in at_root.folders] == [
        ("Plans", "Plans", "Plans", 0), ("Top", "Top", "Top", 0)]
    assert set(BrowsedFolder.__dataclass_fields__) == {
        "base", "relative_path", "file_count", "folder_count", "total_count"}
