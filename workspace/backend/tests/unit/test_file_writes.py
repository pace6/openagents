"""Exercise the Files write decisions, their refusal order and their commit points with memory ports."""

import asyncio
import hashlib
from dataclasses import dataclass, field
from datetime import datetime

import pytest

from app.business.file_writes import (
    UPLOADER, BotChange, BotUpload, BotWake, EntryTrashed, FileInPlace, FileMoved, FileWriter, FileWrites,
    FolderMoved, NewFile, NoFileWrites, SentBytes, SentUrl, SingleUpload,
)
from app.business.files import (
    AgentReader, BotReader, FileRejected, MachineReader, PersonReader, RequestCredential, RightFact,
)
from app.business.owned_changes import FileChangeKind


@dataclass
class File:
    id: str
    filename: str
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
        self.storage_key = self.storage_key or f"key-{self.id}"


@dataclass(frozen=True, eq=False)
class Held:
    reader: object

    @property
    def agent_name(self):
        return getattr(self.reader, "agent_name", None)


def name_of(reader) -> str:
    reader = reader.reader if isinstance(reader, Held) else reader
    return getattr(reader, "email", None) or reader.agent_name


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
    def __init__(self, log, *files):
        self.log = log
        self.records = {f.id: f for f in files}
        self.replace_ok = True

    def workspace_id(self):
        return "w1"

    def _active(self):
        return [f for f in self.records.values() if f.status == "active"]

    def in_folder(self, path):
        return [f for f in self._active() if f.filename.startswith(f"{path}/")]

    def folder_named(self, path):
        if not path:
            return None
        if any(f.filename.startswith(f"{path}/") for f in self._active()):
            return path
        hit = next((f.filename for f in self._active() if f.filename.lower().startswith(f"{path.lower()}/")), None)
        return hit[:len(path)] if hit else None

    def at(self, path):
        return [f for f in self._active() if f.filename == path]

    def active_names(self):
        return {f.filename for f in self._active()}

    def active(self, file_id):
        found = self.records.get(file_id)
        return found if found is not None and found.status == "active" else None

    def at_path(self, path):
        return next((f for f in self._active() if f.filename == path), None)

    def trashed(self):
        return [f for f in self.records.values() if f.status == "deleted"]

    def add(self, new: NewFile, *, flush):
        self.log.append(("add", new.filename, flush))
        record = File(new.id, new.filename, visibility=new.visibility, content_type=new.content_type, size=new.size,
                      storage_key=new.storage_key, uploaded_by=new.uploaded_by, owner=new.owner,
                      channel_name=new.channel_name)
        self.records[record.id] = record
        return record

    def save(self, file):
        self.log.append(("save", file.id))

    def remove(self, file):
        self.log.append(("remove", file.id))
        del self.records[file.id]

    def replace_content(self, file, old_key, new_key, size):
        self.log.append(("replace", file.id))
        if not self.replace_ok or file.storage_key != old_key:
            return False
        file.storage_key, file.size = new_key, size
        return True


class MemoryContent:
    def __init__(self, log, stored=None):
        self.log = log
        self.stored = dict(stored or {})
        self.refuse_store = None
        self.failing_drops = set()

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


@dataclass
class MemoryAccess:
    log: list
    reads: dict = field(default_factory=dict)      # reader name -> file ids it reads
    acts: dict = field(default_factory=dict)       # reader name -> file ids it acts on
    manages: dict = field(default_factory=dict)    # reader name -> file ids it manages
    inherited: set = field(default_factory=set)    # (reader name, file id, right): a right from the bot's owner
    roles: dict = field(default_factory=dict)      # email -> role in the Workspace
    protected: bool = True                         # the Workspace has a shared credential or requires login

    def hold(self, reader):
        held = Held(reader)
        self.log.append(("hold", name_of(reader)))
        return held

    def readable(self, reader, file):
        self.log.append(("readable", file.id))
        return file.visibility == "public" or file.id in self.reads.get(name_of(reader), ())

    def right(self, reader, file, right):
        self.log.append(("right", right, file.id))
        pool = self.reads if right == "read" else self.acts
        allowed = file.id in pool.get(name_of(reader), ()) or (right == "read" and file.visibility == "public")
        return RightFact(allowed, (name_of(reader), file.id, right) in self.inherited)

    def manageable(self, reader, file):
        self.log.append(("manageable", file.id))
        return file.id in self.manages.get(name_of(reader), ())

    def file_metadata(self, reader, file):
        return {"visibility": file.visibility}

    def person(self, email):
        return PersonReader(email, self.roles.get(email))

    def credential_holds(self, credential, role):
        # As the Access rule: in a protected Workspace only the test member token holds a role,
        # and a request with no credential holds none. An open Workspace (no shared credential,
        # no required login) lets every request through, with or without a credential.
        self.log.append(("holds", role))
        if not self.protected:
            return True
        return credential.token == "member-token" and role in ("member", "viewer")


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


ALICE = PersonReader("alice@test", "member")
BOB = PersonReader("bob@test", "member")
MACHINE = MachineReader()
NO_CREDENTIAL = RequestCredential(None, None)
MEMBER_TOKEN = RequestCredential("member-token", None)


def as_writer(reader, source=None, credential=NO_CREDENTIAL):
    return FileWriter(reader, credential, source)


@pytest.fixture
def log():
    return []


def writes(log, *files, max_size=100, placement=None, notes=None, downloads=None, events=None, **access):
    records = MemoryRecords(log, *files)
    content = MemoryContent(log, {f.storage_key: b"old text" for f in files})
    access = MemoryAccess(log, **access)

    def bot_reader(agent_name, owner_email):
        return BotReader(access.hold(AgentReader(agent_name, owner_email)), False)

    ops = FileWrites(MemoryWork(log), records, content, access, MemoryLinks(log),
                     placement or MemoryPlacement(log), notes or MemoryNotes(log),
                     downloads or MemoryDownloads(log), events or MemoryEvents(log), lambda: max_size, bot_reader)
    return ops, records, content


def run(coroutine):
    return asyncio.run(coroutine)


def commits(log):
    return log.count("commit")


def rejected(call) -> FileRejected:
    with pytest.raises(FileRejected) as caught:
        call()
    return caught.value


def rejected_async(coroutine) -> FileRejected:
    return rejected(lambda: run(coroutine))


@dataclass
class Incoming:
    filename: str | None
    data: bytes = b"abc"
    content_type: str | None = "text/plain"

    async def read(self):
        return self.data


# -- upload_file ------------------------------------------------------------------

def _single(name="a.txt", data=b"abc", room=None, visibility=None, uploader="human:user", owner=UPLOADER, url=None):
    sent = SentUrl(url, name) if url is not None else SentBytes(name, data, "text/plain")
    return SingleUpload(sent, room, None, visibility, uploader, owner)


def test_an_upload_keeps_its_own_facts_after_the_record_changes(log):
    ops, _, _ = writes(log)
    uploaded = run(ops.upload_file(as_writer(ALICE), _single()))
    filename = uploaded.record.filename
    uploaded.record.filename, uploaded.record.size = "Moved/b.txt", 99
    assert (uploaded.filename, uploaded.content_type, uploaded.size) == (filename, "text/plain", 3)


def test_an_upload_commits_only_when_its_event_was_staged(log):
    ops, records, content = writes(log, events=MemoryEvents(log, allowed=False))
    uploaded = run(ops.upload_file(as_writer(ALICE, credential=MEMBER_TOKEN), _single()))
    # The event is asked with the credential the writer carries.
    assert ("stage", FileChangeKind.UPLOADED, MEMBER_TOKEN) in log and commits(log) == 0
    # Nothing is saved, and the stored content stays.
    assert uploaded.record.filename in records.active_names() and content.stored

    log.clear()
    ops.events = MemoryEvents(log)
    run(ops.upload_file(as_writer(ALICE), _single()))
    assert log[-3:] == [("stage", FileChangeKind.UPLOADED, NO_CREDENTIAL), "write", "commit"]


def test_a_bare_name_lands_in_the_placed_folder_and_a_path_lands_as_given(log):
    ops, _, _ = writes(log)
    bare = run(ops.upload_file(as_writer(ALICE), _single("a.txt")))
    given = run(ops.upload_file(as_writer(ALICE), _single("Reports/a.txt")))
    assert bare.record.filename == "people/alice@test/2026-12-08/a.txt"
    assert given.record.filename == "Reports/a.txt"


def test_a_bare_name_with_no_placed_folder_goes_to_uploaded_files(log):
    ops, _, _ = writes(log, placement=MemoryPlacement(log, folder=None))
    uploaded = run(ops.upload_file(as_writer(ALICE), _single("x\x00.txt")))
    assert uploaded.record.filename == "uploaded_files/x.txt"


def test_an_uploads_owner_and_visibility_follow_its_caller(log):
    ops, _, _ = writes(log)
    person = run(ops.upload_file(as_writer(ALICE), _single(room="r1")))
    machine = run(ops.upload_file(as_writer(MACHINE, "connector"), _single(uploader="connector", owner="connector")))
    assert (person.record.owner, person.record.visibility, person.record.channel_name) == ("human:alice@test", None, "r1")
    assert (machine.record.owner, machine.record.visibility) == ("connector", "public")


def test_an_assistant_notes_upload_is_private_owned_by_its_bot_and_commits_through_the_note(log):
    note = Note("writer", "bee@test")
    ops, _, _ = writes(log, notes=MemoryNotes(log, {"note-1": note}))
    writer = as_writer(AgentReader("writer", "alice@test"), "openagents:writer")
    uploaded = run(ops.upload_file(writer, _single(room="note-1", uploader="openagents:writer")))
    assert (uploaded.uploaded_by, uploaded.room, uploaded.note) == ("openagents:writer", None, note)
    assert (uploaded.record.visibility, uploaded.record.owner) == ("private", "openagents:writer")
    assert ("placement", None, "human:bee@test") in log
    assert not any(isinstance(c, tuple) and c[0] == "stage" for c in log) and commits(log) == 0
    assert log[-1] == ("note_commit", uploaded.record.storage_key)


def test_an_assistant_note_that_is_gone_refuses_before_any_download_or_write(log):
    ops, _, content = writes(log, notes=MemoryNotes(log, {}))
    refused = rejected_async(ops.upload_file(as_writer(AgentReader("writer", None)),
                                             _single(data=None, room="note-1", url="https://x.test/a")))
    assert refused.reason == "gone" and not any(c[0] in ("fetch", "store") for c in log if isinstance(c, tuple))


def test_a_url_upload_downloads_before_it_places_or_stores_and_names_its_source(log):
    ops, _, _ = writes(log)
    uploaded = run(ops.upload_file(as_writer(ALICE), _single(None, data=None, url="https://x.test/pic.png")))
    steps = [c[0] for c in log if isinstance(c, tuple) and c[0] in ("fetch", "placement", "store", "add")]
    assert steps == ["fetch", "placement", "store", "add"]
    assert uploaded.record.filename.endswith("/pic.png") and uploaded.record.content_type == "image/png"
    assert (uploaded.filename, uploaded.content_type, uploaded.size) == \
        (uploaded.record.filename, "image/png", len(b"downloaded"))


def test_a_refused_download_writes_nothing(log):
    ops, _, _ = writes(log, downloads=MemoryDownloads(log, FileRejected("invalid", "URL returned a web page")))
    assert rejected_async(ops.upload_file(as_writer(ALICE), _single(data=None, url="u"))).reason == "invalid"
    assert not any(isinstance(c, tuple) and c[0] in ("store", "add") for c in log)


def test_a_store_that_refuses_the_content_is_an_invalid_upload(log):
    ops, _, content = writes(log)
    content.refuse_store = "bad key"
    refused = rejected_async(ops.upload_file(as_writer(ALICE), _single()))
    assert (refused.reason, refused.message) == ("invalid", "bad key")


# -- upload_files -----------------------------------------------------------------

def test_a_batch_skips_each_bad_file_with_its_reason_and_commits_the_rest_once(log):
    taken = File("t", "Docs/taken.txt")
    ops, records, _ = writes(log, taken, reads={"alice@test": {"t"}}, max_size=5)
    batch = run(ops.upload_files(as_writer(ALICE), "Docs", [
        Incoming(".keep"), Incoming("big.bin", b"123456"), Incoming("taken.txt"), Incoming("new.txt"),
    ], "error", None, None))
    assert batch.skipped == [
        {"filename": ".keep", "reason": "invalid_name"},
        {"filename": "big.bin", "reason": "too_large", "detail": "Maximum size: 0MB"},
        {"filename": "taken.txt", "reason": "exists"},
    ]
    assert [f.record.filename for f in batch.files] == ["Docs/new.txt"] and commits(log) == 1
    assert [c.type for c in batch.changes] == [FileChangeKind.UPLOADED]


def test_a_batch_renames_into_the_next_free_name_including_names_it_handed_out(log):
    ops, _, _ = writes(log, File("t", "Docs/a.txt", visibility="public"))
    batch = run(ops.upload_files(as_writer(ALICE), "Docs", [Incoming("a.txt"), Incoming("a.txt")], "rename",
                                 None, None))
    assert [f.record.filename for f in batch.files] == ["Docs/a (2).txt", "Docs/a (3).txt"]


def test_a_name_only_unreadable_files_hold_gets_the_next_free_name_whatever_the_conflict_mode(log):
    ops, _, _ = writes(log, File("t", "Docs/a.txt"))
    batch = run(ops.upload_files(as_writer(ALICE), "Docs", [Incoming("a.txt")], "error", None, None))
    assert [f.record.filename for f in batch.files] == ["Docs/a (2).txt"] and batch.skipped == []


def test_replace_needs_the_act_right_on_the_old_file_and_moves_its_links(log):
    old = File("old", "Docs/a.txt", visibility="public")
    ops, _, _ = writes(log, old)
    refused = run(ops.upload_files(as_writer(ALICE), "Docs", [Incoming("a.txt")], "replace", None, None))
    assert refused.skipped == [{"filename": "a.txt", "reason": "no_access"}] and old.status == "active"

    ops, _, _ = writes(log, old, acts={"alice@test": {"old"}})
    replaced = run(ops.upload_files(as_writer(ALICE), "Docs", [Incoming("a.txt")], "replace", None, None))
    new_id = replaced.files[0].record.id
    assert old.status == "deleted" and replaced.files[0].replaced
    assert ("links_move", ["old"], new_id) in log


def test_a_batch_snapshots_each_record_before_its_commit(log):
    ops, _, _ = writes(log)
    batch = run(ops.upload_files(as_writer(ALICE), None, [Incoming("a.txt")], "rename", "r1", None))
    facts = batch.files[0].record
    assert (facts.filename, facts.channel_name, facts.status) == ("a.txt", "r1", "active")


# -- folders ----------------------------------------------------------------------

def test_a_made_folder_is_a_public_keep_record_and_an_existing_one_is_refused(log):
    ops, records, _ = writes(log, File("k", "Docs/.keep"))
    change = ops.make_folder(as_writer(ALICE), "New")
    keep = next(f for f in records.records.values() if f.filename == "New/.keep")
    assert (keep.visibility, keep.size, keep.owner) == ("public", 0, "human:alice@test")
    assert change.type == FileChangeKind.FOLDER_CREATED and commits(log) == 1
    # The `.keep` is saved holding the event loop: no other request runs between the check and the add.
    assert ("store_now", ".keep") in log and not any(isinstance(c, tuple) and c[0] == "store" for c in log)
    assert rejected(lambda: ops.make_folder(as_writer(ALICE), "Docs")).message == 'Folder "Docs" already exists'


def test_a_folder_rename_refuses_in_order_into_itself_then_unseen_then_not_actable_then_taken(log):
    files = (File("a", "Docs/a.txt"), File("b", "Docs/b.txt"), File("k", "Docs/.keep"), File("o", "Other/x.txt"))
    ops, _, _ = writes(log, *files, reads={"alice@test": {"a"}}, acts={"alice@test": {"a"}})
    assert rejected(lambda: ops.rename_folder(as_writer(ALICE), "Nope", "Nope/In")).message == \
        "Cannot move a folder into itself"
    assert ops.rename_folder(as_writer(ALICE), "Nope", "Nope") == (0, None)
    assert commits(log) == 0 and not any(isinstance(c, tuple) and c[0] == "hold" for c in log)
    assert rejected(lambda: ops.rename_folder(as_writer(ALICE), "Nope", "X")).reason == "missing"
    refused = rejected(lambda: ops.rename_folder(as_writer(ALICE), "Docs", "Other"))
    # The private `.keep` does not lock the folder; `b`, unseen, does.
    assert (refused.reason, refused.message) == ("forbidden", "You cannot change 1 of the files in this folder")

    ops, _, _ = writes(log, *files, reads={"alice@test": {"a"}}, acts={"alice@test": {"a", "b"}})
    assert rejected(lambda: ops.rename_folder(as_writer(ALICE), "Docs", "Other")).message == \
        'Folder "Other" already exists'
    count, change = ops.rename_folder(as_writer(ALICE), "Docs", "Moved")
    assert count == 3 and change.payload == {"path": "Docs", "new_path": "Moved", "count": 3}
    assert {f.filename for f in files[:3]} == {"Moved/a.txt", "Moved/b.txt", "Moved/.keep"}


def test_the_legacy_folder_delete_revokes_every_records_links_and_commits(log):
    files = (File("a", "Docs/a.txt", visibility="public"), File("k", "Docs/.keep"))
    ops, _, _ = writes(log, *files, acts={"alice@test": {"a"}})
    count, change = ops.delete_folder(as_writer(ALICE), "Docs")
    assert count == 2 and all(f.status == "deleted" and f.trash_id is None for f in files)
    assert log[-3:] == [("revoke", ["a", "k"]), "write", "commit"]
    assert change.type == FileChangeKind.FOLDER_DELETED


# -- move_file ------------------------------------------------------------------

def _mover(source=None, credential=MEMBER_TOKEN):
    return as_writer(ALICE, source, credential)


def test_a_move_checks_keep_then_readable_then_member_then_the_path(log):
    keep = File("k", "Docs/.keep", visibility="public")
    ops, _, _ = writes(log, keep, acts={"alice@test": {"k"}})
    refused = rejected(lambda: ops.move_file(_mover(), keep, "b.txt"))
    assert (refused.reason, refused.message) == ("missing", "File not found") and not log

    file = File("f", "a.txt")
    ops, _, _ = writes(log, file)
    refused = rejected(lambda: ops.move_file(_mover(), file, "b.txt"))
    assert refused.reason == "missing" and ("holds", "member") not in log

    ops, _, _ = writes(log, file, reads={"alice@test": {"f"}})
    # In a protected Workspace a request with no credential holds no role.
    refused = rejected(lambda: ops.move_file(_mover(credential=NO_CREDENTIAL), file, "b.txt"))
    assert (refused.reason, refused.message) == ("forbidden", "Only workspace members can move files")
    assert ("holds", "member") in log


def test_a_move_with_no_credential_passes_the_member_check_in_an_open_workspace(log):
    file = File("f", "a.txt")
    ops, _, _ = writes(log, file, reads={"alice@test": {"f"}}, acts={"alice@test": {"f"}}, protected=False)
    moved = ops.move_file(_mover(credential=NO_CREDENTIAL), file, "b.txt")
    assert ("holds", "member") in log
    assert (file.filename, moved.previous) == ("b.txt", "a.txt") and commits(log) == 1


@pytest.mark.parametrize("path, reason, message", [
    ("Docs/", "invalid", "Invalid file name"),
    ("Nope/b.txt", "missing", 'Folder "Nope" not found'),
    ("Docs", "conflict", '"Docs" already exists'),
    ("b.txt", "conflict", '"b.txt" already exists'),
])
def test_a_refused_move_rolls_back(log, path, reason, message):
    file = File("f", "a.txt")
    ops, _, _ = writes(log, file, File("d", "Docs/x.txt"), File("b", "b.txt"),
                       reads={"alice@test": {"f"}}, acts={"alice@test": {"f"}})
    refused = rejected(lambda: ops.move_file(_mover(), file, path))
    assert (refused.reason, refused.message) == (reason, message)
    assert log[-1] == "rollback" and commits(log) == 0 and file.filename == "a.txt"


def test_a_move_into_a_folder_found_whatever_its_case_commits_and_a_move_in_place_commits_nothing(log):
    file = File("f", "a.txt", channel_name="r1")
    ops, _, _ = writes(log, file, File("d", "Docs/x.txt"), reads={"alice@test": {"f"}}, acts={"alice@test": {"f"}})
    moved = ops.move_file(_mover("openagents:x"), file, "docs/b.txt")
    assert (file.filename, moved.previous) == ("Docs/b.txt", "a.txt") and commits(log) == 1
    assert (moved.change.source, moved.change.target) == ("openagents:x", "channel/r1")
    log.clear()
    assert ops.move_file(_mover(), file, "Docs/b.txt").change is None
    assert commits(log) == 0


def test_a_move_without_the_act_right_is_refused(log):
    file = File("f", "a.txt")
    ops, _, _ = writes(log, file, reads={"alice@test": {"f"}})
    refused = rejected(lambda: ops.move_file(_mover(), file, "b.txt"))
    assert (refused.reason, refused.message) == ("forbidden", "No access to this file")


# -- delete_file ----------------------------------------------------------------

def test_the_one_file_delete_refuses_unseen_then_not_actable(log):
    file = File("f", "a.txt")
    ops, _, _ = writes(log, file)
    assert rejected(lambda: ops.delete_file(as_writer(ALICE), file)).reason == "missing"
    ops, _, _ = writes(log, file, reads={"alice@test": {"f"}})
    assert rejected(lambda: ops.delete_file(as_writer(ALICE), file)).message == \
        "No access to this file"
    assert file.status == "active"


def test_the_one_file_delete_commits_only_when_its_event_was_staged(log):
    file = File("f", "a.txt", visibility="public")
    ops, _, _ = writes(log, file, acts={"alice@test": {"f"}}, events=MemoryEvents(log, allowed=False))
    ops.delete_file(as_writer(ALICE, "openagents:x"), file)
    assert file.status == "deleted" and file.trash_id is None and ("revoke", ["f"]) in log and commits(log) == 0
    log.clear()
    ops.events = MemoryEvents(log)
    ops.delete_file(as_writer(ALICE, credential=MEMBER_TOKEN), file)
    assert log[-3:] == [("stage", FileChangeKind.DELETED, MEMBER_TOKEN), "write", "commit"]


# -- set_file_visibility -----------------------------------------------------------

def test_visibility_is_refused_as_missing_when_the_caller_neither_manages_nor_reads(log):
    file = File("f", "a.txt")
    ops, _, _ = writes(log, file)
    assert rejected(lambda: ops.set_file_visibility(as_writer(ALICE), file, "public")).reason == "missing"
    ops, _, _ = writes(log, file, reads={"alice@test": {"f"}})
    assert rejected(lambda: ops.set_file_visibility(as_writer(ALICE), file, "public")).message == \
        "Only the file's owner or an admin can change who sees it"


@pytest.mark.parametrize("asked, room, outcome", [
    ("Public", None, "public"),
    ("team", None, "public"),
    ("inherit", "r1", None),
    ("", "r1", None),
    ("inherit", None, "Only files attached to a thread can inherit its visibility"),
    ("secret", None, "visibility must be 'private', 'public' or 'inherit'"),
])
def test_a_managers_visibility_change(log, asked, room, outcome):
    file = File("f", "a.txt", channel_name=room)
    ops, _, _ = writes(log, file, manages={"alice@test": {"f"}})
    if outcome is not None and " " in outcome:
        assert rejected(lambda: ops.set_file_visibility(as_writer(ALICE), file, asked)).message == outcome
        assert commits(log) == 0
    else:
        ops.set_file_visibility(as_writer(ALICE), file, asked)
        assert file.visibility == outcome and commits(log) == 1


def test_no_visibility_asked_still_commits_and_changes_nothing(log):
    file = File("f", "a.txt")
    ops, _, _ = writes(log, file, manages={"alice@test": {"f"}})
    held = ops.set_file_visibility(as_writer(ALICE), file, None)
    assert file.visibility == "private" and ("save", "f") not in log and commits(log) == 1
    assert held.reader is ALICE


# -- replace_file ------------------------------------------------------------------

def _markdown(**kwargs):
    return File("m", "notes.md", content_type="text/markdown", **kwargs)


def test_an_edit_refuses_in_order_unseen_then_not_markdown_then_not_actable_then_too_large(log):
    text = File("t", "a.txt", visibility="public")
    ops, _, _ = writes(log, _markdown(), text, max_size=3)
    assert rejected_async(ops.replace_file(as_writer(ALICE), _markdown(), "x", None)).reason == "missing"
    assert rejected_async(ops.replace_file(as_writer(ALICE), text, "x", None)).message == \
        "Only markdown files can be edited"
    public = _markdown(visibility="public")
    assert rejected_async(ops.replace_file(as_writer(ALICE), public, "x", None)).message == \
        "No permission to edit this file"
    ops, _, _ = writes(log, public, acts={"alice@test": {"m"}}, max_size=3)
    assert rejected_async(ops.replace_file(as_writer(ALICE), public, "four", None)).message == \
        "File too large. Maximum size: 0MB"


def test_an_edit_from_a_stale_text_is_a_conflict_before_anything_is_stored(log):
    file = _markdown(visibility="public")
    ops, _, _ = writes(log, file, acts={"alice@test": {"m"}})
    refused = rejected_async(ops.replace_file(as_writer(ALICE), file, "new", "0" * 64))
    assert refused.reason == "conflict" and not any(isinstance(c, tuple) and c[0] == "store" for c in log)


def test_an_edit_commits_then_drops_the_old_content_and_names_its_editor(log):
    file = _markdown(visibility="public", channel_name="r1")
    ops, _, content = writes(log, file, acts={"alice@test": {"m"}})
    old_key = file.storage_key
    replaced = run(ops.replace_file(as_writer(ALICE), file, "new", hashlib.sha256(b"old text").hexdigest()))
    assert log.index("commit") < log.index(("drop", old_key))
    assert replaced.sha256 == hashlib.sha256(b"new").hexdigest() and file.size == 3
    assert (replaced.change.source, replaced.change.target) == ("human:alice@test", "channel/r1")


def test_an_edit_that_lost_the_race_rolls_back_and_drops_the_new_content(log):
    file = _markdown(visibility="public")
    ops, records, content = writes(log, file, acts={"alice@test": {"m"}})
    records.replace_ok = False
    refused = rejected_async(ops.replace_file(as_writer(ALICE), file, "new", None))
    assert (refused.reason, refused.message) == ("conflict", "This file changed. Reload it before saving.")
    new_key = next(c[1] for c in log if isinstance(c, tuple) and c[0] == "drop")
    assert "rollback" in log and new_key != file.storage_key and commits(log) == 0


def test_a_failed_drop_of_the_old_content_does_not_fail_the_edit(log):
    file = _markdown(visibility="public")
    ops, _, content = writes(log, file, acts={"alice@test": {"m"}})
    content.failing_drops.add(file.storage_key)
    run(ops.replace_file(as_writer(ALICE), file, "new", None))
    assert commits(log) == 1


# -- the trash ----------------------------------------------------------------------

def test_trash_reports_unseen_and_gone_items_and_refuses_whole_when_one_is_not_actable(log):
    a, b = File("a", "a.txt", visibility="public"), File("b", "b.txt", visibility="public")
    ops, _, _ = writes(log, a, b, File("c", "c.txt"), acts={"alice@test": {"a"}})
    refused = rejected(lambda: ops.trash(as_writer(ALICE), ["a", "b"], []))
    assert refused.reason == "forbidden" and a.status == "active" and commits(log) == 0

    entries, not_found, events = ops.trash(as_writer(ALICE), ["a", "c", "gone", "a"], ["Nope"])
    assert not_found == ["c", "gone", "a", "Nope"] and a.status == "deleted" and a.trash_path == "a.txt"
    assert [e["kind"] for e in entries] == ["file"] and [e.type for e in events] == [FileChangeKind.DELETED]
    assert ("revoke", ["a"]) in log and commits(log) == 1


def test_a_trashed_folder_is_one_entry_counting_its_files_without_the_keep(log):
    files = (File("a", "Docs/a.txt", visibility="public", size=5), File("k", "Docs/.keep", visibility="public"))
    ops, _, _ = writes(log, *files, acts={"alice@test": {"a"}})
    entries, _, _ = ops.trash(as_writer(ALICE), [], ["Docs"])
    assert entries[0]["file_count"] == 1 and entries[0]["size"] == 5
    assert files[0].trash_id == files[1].trash_id == entries[0]["trash_id"]


def test_a_restore_commits_only_when_an_entry_was_restored_and_renames_a_taken_name(log):
    trashed = File("a", "a.txt", visibility="public", status="deleted", trash_id="t1")
    ops, _, _ = writes(log, trashed, File("n", "a.txt", visibility="public"), acts={"alice@test": {"a"}})
    assert ops.restore(as_writer(ALICE), ["nope"]) == ([], ["nope"], []) and commits(log) == 0
    entries, _, events = ops.restore(as_writer(ALICE), ["t1"])
    assert trashed.filename == "a (2).txt" and entries[0]["renamed_count"] == 1 and commits(log) == 1
    assert events[0].payload == {"trash_id": "t1", "count": 1}


def test_a_purge_drops_each_content_before_its_one_commit_and_counts_failed_drops(log):
    files = (File("a", "a.txt", visibility="public", status="deleted", trash_id="t1"),
             File("b", "b.txt", visibility="public", status="deleted", trash_id="t1"))
    ops, records, content = writes(log, *files, acts={"alice@test": {"a", "b"}})
    content.failing_drops.add(files[0].storage_key)
    purged = run(ops.purge(as_writer(ALICE), None))
    assert (purged.purged, purged.entries, purged.storage_errors) == (2, 1, 1)
    assert log.index(("drop", files[1].storage_key)) < log.index("commit") and not records.records
    assert purged.change.payload == {"count": 2}

    log.clear()
    # A purge that finds nothing still commits, and records no event.
    assert run(ops.purge(as_writer(ALICE), ["t9"])).change is None
    assert commits(log) == 1


def _partly_actable(one_entry):
    """A readable, actable trashed file and a readable one the caller may not act on, in one
    trash entry or in two."""
    return (File("a", "a.txt", visibility="public", status="deleted", trash_id="t1"),
            File("b", "b.txt", visibility="public", status="deleted", trash_id="t1" if one_entry else "t2"))


@pytest.mark.parametrize("one_entry", [True, False])
def test_a_restore_with_a_record_the_caller_may_not_act_on_restores_nothing(log, one_entry):
    files = _partly_actable(one_entry)
    ops, _, _ = writes(log, *files, acts={"alice@test": {"a"}})
    refused = rejected(lambda: ops.restore(as_writer(ALICE), ["t1", "t2"]))
    assert refused.reason == "forbidden" and commits(log) == 0
    assert all(f.status == "deleted" for f in files) and not any(isinstance(c, tuple) and c[0] == "save" for c in log)


@pytest.mark.parametrize("one_entry", [True, False])
def test_a_purge_with_a_record_the_caller_may_not_act_on_drops_nothing(log, one_entry):
    files = _partly_actable(one_entry)
    ops, records, content = writes(log, *files, acts={"alice@test": {"a"}})
    refused = rejected_async(ops.purge(as_writer(ALICE), ["t1", "t2"]))
    assert refused.reason == "forbidden" and commits(log) == 0 and len(records.records) == 2
    assert not any(isinstance(c, tuple) and c[0] in ("drop", "remove") for c in log)


# -- bots -------------------------------------------------------------------------

def test_a_bot_changes_files_only_while_its_owner_is_in_the_team(log):
    ops, _, _ = writes(log, roles={"alice@test": "member"})
    with pytest.raises(NoFileWrites, match="You have no owner in this team"):
        run(ops.bot_change("writer", " ", BotChange("create_folder", "X", None, "", False, "")))
    with pytest.raises(NoFileWrites, match="Your owner is no longer in this team"):
        run(ops.bot_upload("writer", "gone@test", BotWake(None, ""),
                           BotUpload("", False, "a.md", "x", None, None, None, None)))
    assert not any(isinstance(c, tuple) and c[0] == "hold" for c in log)


def _upload(**kwargs):
    fields = dict(folder="", create_folder=False, name="a.md", text="x", base64=None, url=None, content_type=None,
                  visibility=None)
    return BotUpload(**{**fields, **kwargs})


@pytest.mark.parametrize("upload, message", [
    (_upload(base64="eA=="), "Give exactly one of text, base64 or url."),
    (_upload(folder="a//b"), "That is not a folder path."),
    (_upload(folder="Nope"), 'Files has no folder "Nope". Call again with create_folder true to make it.'),
    (_upload(text=None, base64="%%"), "Invalid base64 content"),
    (_upload(name="..", ), 'Give the file a name, e.g. "notes.md".'),
])
def test_a_bots_refused_upload_rolls_back(log, upload, message):
    ops, _, _ = writes(log, roles={"alice@test": "member"})
    refused = rejected_async(ops.bot_upload("writer", "alice@test", BotWake("r1", ""), upload))
    assert refused.message == message and log[-1] == "rollback"


def test_a_bots_upload_without_a_folder_goes_where_the_wakes_chat_puts_files(log):
    ops, _, _ = writes(log, roles={"alice@test": "member"})
    run(ops.bot_upload("writer", "alice@test", BotWake(None, "human:bee@test"), _upload()))
    run(ops.bot_upload("writer", "alice@test", BotWake("r1", "human:bee@test"), _upload()))
    assert [c for c in log if isinstance(c, tuple) and c[0] == "placement"] == [
        ("placement", None, "human:bee@test"), ("placement", "r1", None)]


def test_a_bots_upload_takes_a_free_name_and_its_room_or_asked_visibility(log):
    ops, _, _ = writes(log, File("t", "Notes/a.md", visibility="public"), roles={"alice@test": "member"})
    in_room = run(ops.bot_upload("writer", "alice@test", BotWake("r1", ""), _upload(folder="notes")))
    asked = run(ops.bot_upload("writer", "alice@test", BotWake("r1", ""), _upload(folder="Notes", visibility="public")))
    assert (in_room.target, in_room.leaf, in_room.visibility, in_room.record.channel_name) == \
        ("Notes/a (2).md", "a.md", None, "r1")
    assert (asked.target, asked.visibility, asked.record.channel_name) == ("Notes/a (3).md", "public", None)
    assert in_room.record.owner == "openagents:writer"
    assert commits(log) == 2 and len(in_room.changes) == 1


def test_a_bots_upload_into_an_assistant_note_is_private_and_records_no_event(log):
    notes = MemoryNotes(log, {"note-1": Note("writer", "bee@test")})
    ops, _, _ = writes(log, roles={"alice@test": "member"}, notes=notes)
    uploaded = run(ops.bot_upload("writer", "alice@test", BotWake("note-1", ""), _upload()))
    assert uploaded.visibility == "private" and uploaded.changes == [] and commits(log) == 0
    assert ("placement", None, "human:bee@test") in log
    # The note's own commit (UploadNotes.commit) saves it.
    assert log[-1] == ("note_commit", uploaded.record.storage_key)
    assert ("store_now", "a.md") in log


def _change(action, path="", file_id=None, to="", create=False, trash_id=""):
    return BotChange(action, path, file_id, to, create, trash_id)


def test_a_bots_restore_needs_every_record_of_the_entry_readable(log):
    files = (File("a", "D/a.txt", visibility="public", status="deleted", trash_id="t1"),
             File("b", "D/b.txt", status="deleted", trash_id="t1"))
    ops, _, _ = writes(log, *files, roles={"alice@test": "member"}, acts={"writer": {"a", "b"}})
    refused = rejected_async(ops.bot_change("writer", "alice@test", _change("restore", trash_id="t1")))
    assert refused.message == "No trash entry with that trash_id that you may see." and log[-1] == "rollback"


def test_a_shared_bot_cannot_use_its_owners_rights(log):
    file = File("a", "a.txt", visibility="public")
    ops, _, _ = writes(log, file, roles={"alice@test": "member"}, acts={"writer": {"a"}},
                       inherited={("writer", "a", "act")})
    ops.bot_reader = lambda agent, owner: BotReader(Held(AgentReader(agent, owner)), True)
    refused = rejected_async(ops.bot_change("writer", "alice@test", _change("trash", file_id="a")))
    assert refused.reason == "forbidden" and file.status == "active"


def test_a_bots_trash_move_and_folder_move(log):
    files = (File("a", "D/a.txt", visibility="public"), File("k", "E/.keep", visibility="public"))
    ops, _, _ = writes(log, *files, roles={"alice@test": "member"}, acts={"writer": {"a", "k"}})
    in_place = run(ops.bot_change("writer", "alice@test", _change("move", "D/a.txt", to="D/")))
    assert in_place == FileInPlace("D/a.txt") and commits(log) == 0
    moved = run(ops.bot_change("writer", "alice@test", _change("move", file_id="a", to="e/")))
    assert isinstance(moved, FileMoved) and (moved.path, moved.previous) == ("E/a.txt", "D/a.txt")
    folder = run(ops.bot_change("writer", "alice@test", _change("move", "E", to="F/G", create=True)))
    assert isinstance(folder, FolderMoved) and (folder.path, folder.previous, folder.count) == ("F/G", "E", 2)
    trashed = run(ops.bot_change("writer", "alice@test", _change("trash", "F/G")))
    assert isinstance(trashed, EntryTrashed) and trashed.entry["kind"] == "folder" and commits(log) == 3


@pytest.mark.parametrize("change, message", [
    (_change("purge", "D"), "action is one of create_folder, move, trash, restore."),
    (_change("trash"), "Give a path or a file_id."),
    (_change("trash", file_id="nope"), "No file there that you may see."),
    (_change("trash", "Nope"), 'No file or folder "Nope" that you may see.'),
    (_change("move", "D/a.txt"), "Give the new path in to."),
    (_change("create_folder", "D"), 'Folder "D" already exists'),
    (_change("restore"), "Give the trash_id workspace_list_files lists with trash true."),
])
def test_a_bots_refused_change(log, change, message):
    ops, _, _ = writes(log, File("a", "D/a.txt", visibility="public"), roles={"alice@test": "member"})
    assert rejected_async(ops.bot_change("writer", "alice@test", change)).message == message
