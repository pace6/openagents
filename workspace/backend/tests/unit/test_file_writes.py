"""Exercise the Files write decisions, their refusal order and their commit points with memory ports."""

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from app.business.file_writes import (
    UPLOADER, BotChange, BotUpload, BotWake, EntryTrashed, FileInPlace, FileMoved, FileWriter, FileWrites,
    FolderMoved, NoFileWrites, SentBytes, SentUrl, SingleUpload,
)
from app.business.files import (
    AgentReader, BotReader, BrowseQuery, FileReads, FileRejected, MachineReader, PersonReader, RequestCredential,
)
from app.business.owned_changes import FileChangeKind

from tests.fakes.files import (
    File, Held, MemoryAccess, MemoryContent, MemoryDownloads, MemoryEvents, MemoryLinks, MemoryNotes,
    MemoryPlacement, MemoryRecords, MemoryWork, Note,
)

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
    access = MemoryAccess(log, **access)
    records = MemoryRecords(log, *files, access=access)
    content = MemoryContent(log, {f.storage_key: b"old text" for f in files})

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


def test_batch_upload_uses_root_or_the_selected_folder_and_discards_directory_parts(log):
    ops, _, _ = writes(log)
    writer = as_writer(MACHINE)
    for folder, uploads, expected in (
        ("docs", [Incoming("report.pdf", b"pdf-bytes", "application/pdf")], ["docs/report.pdf"]),
        (None, [Incoming("top.txt", b"x")], ["top.txt"]),
        ("batch", [Incoming("a.txt", b"a"), Incoming("b.png", b"b", "image/png"),
                   Incoming("c.csv", b"c", "text/csv")], ["batch/a.txt", "batch/b.png", "batch/c.csv"]),
        ("docs", [Incoming("../../etc/passwd", b"x")], ["docs/passwd"]),
        ("docs", [Incoming(".keep", b""), Incoming("real.txt", b"x")], ["docs/real.txt"]),
    ):
        uploaded = run(ops.upload_files(writer, folder, uploads, "rename", None, None))
        assert [file.record.filename for file in uploaded.files] == expected
    assert uploaded.skipped == [{"filename": ".keep", "reason": "invalid_name"}]
    ops, rows, content = writes(log)
    made = run(ops.upload_files(writer, "docs", [Incoming("note.md", b"# hi", "text/markdown")], "rename", None, None))
    reads = FileReads(rows, content, rows.access, lambda: 100)
    assert names_in(reads, "docs") == ["note.md"] and made.files[0].record.filename == "docs/note.md"


def test_batch_upload_preserves_numbering_duplicate_names_dotfiles_and_conflict_modes(log):
    ops, records, _ = writes(log)
    writer = as_writer(MACHINE)

    def upload(folder, incoming, mode="rename"):
        return run(ops.upload_files(writer, folder, incoming, mode, None, None))

    for path in ("docs/a.txt", "docs/a (2).txt", "docs/a (3).txt"):
        (uploaded,) = upload("docs", [Incoming("a.txt", b"x")]).files
        assert (uploaded.name, uploaded.record.filename) == ("a.txt", path)
    duplicates = upload("docs", [Incoming("dup.txt", b"1"), Incoming("dup.txt", b"2")])
    assert [file.record.filename for file in duplicates.files] == ["docs/dup.txt", "docs/dup (2).txt"]
    upload("cfg", [Incoming(".env", b"1")])
    (dotfile,) = upload("cfg", [Incoming(".env", b"2")]).files
    assert dotfile.record.filename == "cfg/.env (2)"

    (old,) = upload("docs", [Incoming("r.txt", b"v1")]).files
    skipped = upload("docs", [Incoming("r.txt", b"v2"), Incoming("new.txt", b"x")], "error")
    assert skipped.skipped == [{"filename": "r.txt", "reason": "exists"}]
    assert [file.record.filename for file in skipped.files] == ["docs/new.txt"]
    (replacement,) = upload("docs", [Incoming("r.txt", b"v2")], "replace").files
    assert replacement.replaced and replacement.record.id != old.record.id
    assert [file.id for file in records.at("docs/r.txt")] == [replacement.record.id]
    assert records.records[old.record.id].status == "deleted"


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


def test_a_file_can_be_renamed_moved_to_an_existing_folder_and_sent_to_the_root(log):
    row = File("quote", "Inbox/quote.pdf", visibility="public")
    ops, _, _ = writes(log, row, File("existing", "Contracts/old.pdf"), acts={"alice@test": {row.id}})
    writer = as_writer(ALICE, credential=MEMBER_TOKEN)
    for path, previous, resulting in (
        ("Inbox/quote-v2.pdf", "Inbox/quote.pdf", "Inbox/quote-v2.pdf"),
        ("contracts/quote-v2.pdf", "Inbox/quote-v2.pdf", "Contracts/quote-v2.pdf"),
        ("quote-v2.pdf", "Contracts/quote-v2.pdf", "quote-v2.pdf"),
    ):
        moved = ops.move_file(writer, row, path)
        assert (moved.previous, row.filename) == (previous, resulting)
    same = ops.move_file(writer, row, "quote-v2.pdf")
    assert same.change is None and row.filename == "quote-v2.pdf" and commits(log) == 3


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


def test_a_bots_upload_checks_the_same_size_encoding_name_and_input_exclusivity(log):
    limit = 1024 * 1024
    ops, records, content = writes(log, roles={"alice@test": "member"}, max_size=limit)
    for upload, message in (
        (_upload(name="big.txt", text="x" * (limit + 1)), "File too large. Maximum size: 1MB"),
        (_upload(name="b.bin", text=None, base64="not base64!"), "Invalid base64"),
        (_upload(name=".keep", text=""), "name"),
        (_upload(name="t.md", text="a", base64="YQ=="), "exactly one"),
        (_upload(name="t.md", text="a", folder="../etc"), "folder path"),
    ):
        denied = rejected_async(ops.bot_upload("writer", "alice@test", BotWake("general", ""), upload))
        assert denied.reason == "invalid" and message.lower() in denied.message.lower()
    assert records.records == {} and content.stored == {} and commits(log) == 0


def test_a_bot_renames_moves_and_creates_folders_with_case_and_collision_checks(log):
    q3 = File("q3", "Reports/q3.md", visibility="public")
    salary = File("salary", "Reports/salary.md")
    ops, records, _ = writes(log, q3, salary, roles={"alice@test": "member"},
                             reads={"writer": {"salary"}}, acts={"writer": {"q3", "salary"}})

    def change(action, **fields):
        return ops.bot_change("writer", "alice@test", _change(action, **fields))

    run(change("create_folder", path="Plans"))
    assert records.at_path("Plans/.keep").visibility == "public"
    assert rejected_async(change("create_folder", path="plans")).reason == "invalid"
    run(change("move", file_id=q3.id, to="Plans/"))
    assert q3.filename == "Plans/q3.md"
    run(change("move", path="Plans/q3.md", to="Plans/q3-final.md"))
    assert q3.filename == "Plans/q3-final.md"
    assert rejected_async(change("move", file_id=salary.id, to="Plans/q3-final.md")).reason == "conflict"
    assert "create_folder true" in rejected_async(change("move", file_id=salary.id, to="Nowhere/salary.md")).message
    assert salary.filename == "Reports/salary.md"
    run(change("move", path="Plans", to="Archive/Plans", create=True))
    assert q3.filename == "Archive/Plans/q3-final.md" and records.at_path("Archive/Plans/.keep") is not None


def test_a_bot_without_a_member_owner_reads_but_cannot_write_then_a_viewer_owner_can(log):
    q3 = File("q3", "Reports/q3.md", visibility="public")
    board = File("board", "Reports/board.md")
    ops, records, content = writes(log, q3, board, acts={"writer": {"q3"}})
    access = records.access
    reads = FileReads(records, content, access, lambda: 100)
    bot = reads.bot_reader("writer", "alice@test")
    assert reads.bot_files(bot, "") == [q3]
    for blocked in (
        ops.bot_upload("writer", "alice@test", BotWake("general", ""), _upload(name="a.md", text="a")),
        ops.bot_change("writer", "alice@test", _change("trash", file_id=q3.id)),
    ):
        assert "no longer in this team" in rejected_async(blocked).message
    assert commits(log) == 0 and q3.status == "active"

    access.roles["alice@test"] = "viewer"
    saved = run(ops.bot_upload("writer", "alice@test", BotWake("general", ""), _upload(name="a.md", text="a")))
    assert saved.record.owner == "openagents:writer"
    run(ops.bot_change("writer", "alice@test", _change("trash", file_id=q3.id)))
    assert q3.status == "deleted"
    for action, attrs in (("trash", {}), ("move", {"to": "Reports/b.md"})):
        assert rejected_async(ops.bot_change("writer", "alice@test", _change(action, file_id=board.id, **attrs))).reason == "missing"
    access.reads["writer"] = {"board"}
    assert reads.bot_read(bot, board.id, None).file is board
    denied = rejected_async(ops.bot_change("writer", "alice@test", _change("move", file_id=board.id, to="Reports/b.md")))
    assert denied.reason == "forbidden"
    assert (board.status, board.filename) == ("active", "Reports/board.md")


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


def trash_setup(log):
    files = [File(id, path, size=size, content_type=kind, visibility="public")
             for id, path, size, kind in (
                 ("report", "docs/report.pdf", 300, "application/pdf"),
                 ("notes", "docs/notes.md", 40, "text/markdown"),
                 ("data", "docs/deep/data.csv", 120, "text/csv"),
                 ("image", "media/shot.png", 900, "image/png"),
                 ("top", "top.txt", 10, "text/plain"),
                 ("keep", "empty/.keep", 0, "application/octet-stream"),
             )]
    ops, records, content = writes(log, *files)
    reads = FileReads(records, content, records.access, lambda: 100)
    return ops, reads, records, content


def names_in(reads, path=""):
    return [file.relative for file in reads.browse(MACHINE, BrowseQuery(path=path, recursive=True)).files]


def test_trash_one_file_and_a_whole_folder_as_independent_entries(log):
    ops, reads, records, _ = trash_setup(log)
    writer = as_writer(MACHINE)
    assert reads.list_trash(MACHINE) == []
    (folder,), missing, _ = ops.trash(writer, [], ["docs"])
    assert missing == []
    assert (folder["kind"], folder["path"], folder["file_count"], folder["size"]) == ("folder", "docs", 3, 460)
    assert names_in(reads) == ["media/shot.png", "top.txt"]
    (folder,) = reads.list_trash(MACHINE)
    assert [file["filename"] for file in folder["files"]] == ["docs/deep/data.csv", "docs/notes.md", "docs/report.pdf"]
    assert (folder["name"], folder["files"][0]["kind"]) == ("docs", "sheet")
    (single,), missing, _ = ops.trash(writer, ["top"], [])
    assert missing == []
    assert (single["kind"], single["path"], single["file_count"]) == ("file", "top.txt", 1)
    assert names_in(reads) == ["media/shot.png"]
    first_delete = datetime(2026, 12, 1, tzinfo=timezone.utc)
    for file_id in ("data", "notes", "report"):
        records.records[file_id].deleted_at = first_delete
    records.records["top"].deleted_at = first_delete + timedelta(seconds=1)
    listed = reads.list_trash(MACHINE)
    assert [entry["path"] for entry in listed] == ["top.txt", "docs"]
    assert sum(entry["file_count"] for entry in listed) == 4


def test_trash_mixed_targets_empty_folders_and_missing_targets(log):
    writer = as_writer(MACHINE)
    ops, _, _, _ = trash_setup(log)
    entries, missing, _ = ops.trash(writer, ["top"], ["media"])
    assert {entry["kind"] for entry in entries} == {"file", "folder"} and missing == []
    (entry,), missing, _ = ops.trash(writer, [], ["empty"])
    assert (entry["kind"], entry["file_count"], missing) == ("folder", 0, [])
    entries, missing, _ = ops.trash(writer, ["no-such-id"], ["nope"])
    assert entries == [] and set(missing) == {"no-such-id", "nope"}
    ops, _, _, _ = trash_setup(log)
    entries, missing, _ = ops.trash(writer, ["top", "gone"], [])
    assert [entry["path"] for entry in entries] == ["top.txt"] and missing == ["gone"]


def test_old_file_and_folder_deletes_have_separate_trash_entries(log):
    ops, reads, records, _ = trash_setup(log)
    writer = as_writer(MACHINE)
    ops.delete_file(writer, records.records["top"])
    (entry,) = reads.list_trash(MACHINE)
    assert (entry["kind"], entry["path"], entry["deleted_at"], entry["trash_id"]) == ("file", "top.txt", None, "top")
    entries, missing, _ = ops.restore(writer, ["top"])
    assert len(entries) == 1 and missing == [] and "top.txt" in names_in(reads)
    ops.delete_folder(writer, "docs")
    listed = reads.list_trash(MACHINE)
    assert len(listed) == 3 and sum(entry["file_count"] for entry in listed) == 3
    assert [entry["kind"] for entry in listed] == ["file", "file", "file"]


def test_restore_one_entry_or_all_keeps_the_files_and_recreates_the_folder(log):
    writer = as_writer(MACHINE)
    ops, reads, _, _ = trash_setup(log)
    (note,), _, _ = ops.trash(writer, ["top"], [])
    entries, missing, _ = ops.restore(writer, [note["trash_id"]])
    assert len(entries) == 1 and missing == [] and reads.list_trash(MACHINE) == []
    assert "top.txt" in names_in(reads)
    (folder,), _, _ = ops.trash(writer, [], ["docs"])
    assert ops.restore(writer, ["nope"])[0:2] == ([], ["nope"])
    ops.restore(writer, [folder["trash_id"]])
    assert names_in(reads, "docs") == ["deep/data.csv", "notes.md", "report.pdf"]
    (media,), _, _ = ops.trash(writer, [], ["media"])
    assert "media" not in [folder.path for folder in reads.browse(MACHINE, BrowseQuery()).folders]
    ops.restore(writer, [media["trash_id"]])
    assert "media" in [folder.path for folder in reads.browse(MACHINE, BrowseQuery()).folders]
    ops.trash(writer, [], ["docs"])
    ops.trash(writer, ["top"], [])
    entries, missing, _ = ops.restore(writer, None)
    assert sum(entry["file_count"] for entry in entries) == 4 and missing == []
    assert reads.list_trash(MACHINE) == []


def test_restore_numbers_a_file_when_its_original_name_has_been_taken(log):
    writer = as_writer(MACHINE)
    ops, reads, records, _ = trash_setup(log)
    (entry,), _, _ = ops.trash(writer, ["top"], [])
    records.records["new"] = File("new", "top.txt", size=99, visibility="public")
    (restored,), missing, _ = ops.restore(writer, [entry["trash_id"]])
    assert (restored["renamed_count"], restored["files"][0]["filename"], missing) == (1, "top (2).txt", [])
    assert [path for path in names_in(reads) if path.startswith("top")] == ["top (2).txt", "top.txt"]


def test_purge_one_entry_or_all_leaves_active_files_and_refuses_a_purged_entry(log):
    writer = as_writer(MACHINE)
    ops, reads, records, content = trash_setup(log)
    (folder,), _, _ = ops.trash(writer, [], ["docs"])
    (top,), _, _ = ops.trash(writer, ["top"], [])
    assert run(ops.purge(writer, ["nope"])).not_found == ["nope"]
    assert run(ops.purge(writer, [folder["trash_id"]])).purged == 3
    assert [entry["trash_id"] for entry in reads.list_trash(MACHINE)] == [top["trash_id"]]
    assert ops.restore(writer, [folder["trash_id"]])[0:2] == ([], [folder["trash_id"]])
    assert not any(file.filename.startswith("docs/") for file in records.records.values())
    assert names_in(reads) == ["media/shot.png"]
    assert not {"key-report", "key-data", "key-notes"} & set(content.stored)

    ops, reads, _, _ = trash_setup(log)
    ops.trash(writer, ["top"], ["docs"])
    assert run(ops.purge(writer, None)).entries == 2
    assert reads.list_trash(MACHINE) == []
    assert names_in(reads) == ["media/shot.png"]


MIA = PersonReader("mia@acme.test", "member")
OLGA = PersonReader("olga@acme.test", "member")
VIC = PersonReader("vic@acme.test", "viewer")


def protected_file(file_id, filename, *, owner=MIA, visibility="private", **fields):
    return File(file_id, filename, visibility=visibility, owner=f"human:{owner.email}", **fields)


def test_a_private_trash_target_is_hidden_without_read_and_refused_without_act(log):
    secret = protected_file("secret", "notes/secret.txt")
    ops, _, _ = writes(log, secret)
    for reader in (OLGA, VIC):
        assert ops.trash(as_writer(reader), [secret.id], [])[:2] == ([], [secret.id])
        read_only, _, _ = writes(log, secret, reads={reader.email: {secret.id}})
        assert rejected(lambda: read_only.trash(as_writer(reader), [secret.id], [])).reason == "forbidden"
        assert secret.status == "active"
    owner, _, _ = writes(log, secret, acts={MIA.email: {secret.id}})
    assert owner.trash(as_writer(MIA), [secret.id], [])[0] and secret.status == "deleted"


def test_a_trash_request_is_atomic_and_private_keep_does_not_lock_the_folder(log):
    mine = protected_file("mine", "docs/mine.txt", owner=OLGA, visibility="public")
    hers = protected_file("hers", "docs/hers.txt")
    loose = protected_file("loose", "loose.txt", owner=OLGA)
    unseen = protected_file("unseen", "private-docs/hers.txt")
    keep = protected_file("keep", "shared/.keep")
    public = protected_file("public", "shared/pub.txt", visibility="public")
    ops, _, _ = writes(log, mine, hers, loose, unseen, keep, public,
                       acts={OLGA.email: {mine.id, loose.id, public.id}})
    writer = as_writer(OLGA)
    refused = rejected(lambda: ops.trash(writer, [loose.id], ["docs"]))
    assert refused.reason == "forbidden" and "1 of the files" in refused.message
    assert [file.status for file in (mine, hers, loose)] == ["active"] * 3
    assert ops.trash(writer, [], ["private-docs"])[:2] == ([], ["private-docs"])
    assert unseen.status == "active"
    assert ops.trash(writer, [], ["shared"])[0]
    assert (keep.status, public.status) == ("deleted", "deleted")


@pytest.mark.parametrize("reader", [OLGA, VIC])
def test_a_reader_with_act_can_trash_public_files_and_folders(log, reader):
    one = protected_file("one", "pub/one.txt", visibility="public")
    top = protected_file("top", "top.txt", visibility="public")
    ops, _, _ = writes(log, one, top, acts={reader.email: {one.id, top.id}})
    entries, missing, _ = ops.trash(as_writer(reader), [top.id], ["pub"])
    assert len(entries) == 2 and missing == []
    assert (one.status, top.status) == ("deleted", "deleted")


@pytest.mark.parametrize("action", ["restore", "purge"])
def test_trash_selection_keeps_unseen_entries_private_and_refuses_partial_folder_writes(log, action):
    secret = protected_file("secret", "secret.txt", status="deleted", trash_id="secret-entry")
    mine = protected_file("mine", "mine.txt", owner=OLGA, status="deleted", trash_id="mine-entry")
    public = protected_file("public", "pub.txt", visibility="public", status="deleted", trash_id="public-entry")
    folder = protected_file("folder", "docs/mine.txt", owner=OLGA, visibility="public", status="deleted", trash_id="docs")
    hidden = protected_file("hidden", "docs/hers.txt", status="deleted", trash_id="docs")

    def apply(ops, reader, selection):
        if action == "restore":
            return ops.restore(as_writer(reader), selection)[1]
        return run(ops.purge(as_writer(reader), selection)).not_found

    for reader in (OLGA, VIC):
        ops, _, _ = writes(log, secret, mine, public, folder, hidden)
        assert apply(ops, reader, ["secret-entry"]) == ["secret-entry"]
        read_only, _, _ = writes(log, secret, reads={reader.email: {secret.id}})
        assert rejected(lambda: apply(read_only, reader, ["secret-entry"])).reason == "forbidden"
        assert secret.status == "deleted"

        ops, records, _ = writes(log, public, acts={reader.email: {public.id}})
        assert apply(ops, reader, ["public-entry"]) == []
        assert (records.records.get(public.id).status if public.id in records.records else None) == (
            "active" if action == "restore" else None)
        public.status, public.trash_id = "deleted", "public-entry"

    mixed, _, _ = writes(log, folder, hidden, acts={OLGA.email: {folder.id}})
    assert rejected(lambda: apply(mixed, OLGA, ["docs"])).reason == "forbidden"
    assert (folder.status, hidden.status) == ("deleted", "deleted")
    selected, records, _ = writes(log, secret, mine, acts={OLGA.email: {mine.id}})
    assert apply(selected, OLGA, None) == [] and records.records[secret.id].status == "deleted"
    assert (records.records.get(mine.id).status if mine.id in records.records else None) == (
        "active" if action == "restore" else None)
    own, records, _ = writes(log, secret, acts={MIA.email: {secret.id}})
    assert apply(own, MIA, ["secret-entry"]) == []
    assert (records.records.get(secret.id).status if secret.id in records.records else None) == (
        "active" if action == "restore" else None)


def test_folder_rename_and_delete_respect_the_rights_of_every_record(log):
    secret = protected_file("secret", "mine/secret.txt")
    pub = protected_file("pub", "docs/pub.txt", owner=OLGA, visibility="public")
    nested = protected_file("nested", "docs/deep/hers.txt")
    ops, _, _ = writes(log, secret, pub, nested, acts={OLGA.email: {pub.id}, VIC.email: {pub.id}})
    for reader in (OLGA, VIC):
        writer = as_writer(reader)
        assert rejected(lambda: ops.rename_folder(writer, "mine", "taken")).reason == "missing"
        assert rejected(lambda: ops.delete_folder(writer, "mine")).reason == "missing"
        assert rejected(lambda: ops.rename_folder(writer, "docs", "papers")).reason == "forbidden"
        assert rejected(lambda: ops.delete_folder(writer, "docs")).reason == "forbidden"
        assert (secret.filename, pub.filename, nested.filename) == ("mine/secret.txt", "docs/pub.txt", "docs/deep/hers.txt")
        assert [file.status for file in (secret, pub, nested)] == ["active"] * 3
        public = protected_file("public", "pub/one.txt", visibility="public")
        allowed, _, _ = writes(log, public, acts={reader.email: {public.id}})
        assert allowed.rename_folder(writer, "pub", "shared")[0] == 1 and public.filename == "shared/one.txt"
        assert allowed.delete_folder(writer, "shared")[0] == 1 and public.status == "deleted"

    owner, _, _ = writes(log, secret, acts={MIA.email: {secret.id}})
    writer = as_writer(MIA)
    assert owner.rename_folder(writer, "mine", "ours")[0] == 1 and secret.filename == "ours/secret.txt"
    assert owner.delete_folder(writer, "ours")[0] == 1 and secret.status == "deleted"


def test_batch_replace_keeps_an_unseen_or_read_only_file_but_allows_a_file_the_reader_can_change(log):
    for reader in (OLGA, VIC):
        private = protected_file("private", "docs/a.txt")
        public = protected_file("public", "docs/a.txt", visibility="public")
        writer = as_writer(reader)
        for mode in ("replace", "error"):
            ops, _, _ = writes(log, private)
            result = run(ops.upload_files(writer, "docs", [Incoming("a.txt", b"new")], mode, None, None))
            assert result.skipped == []
            assert (result.files[0].record.filename, result.files[0].replaced) == ("docs/a (2).txt", False)
            assert private.status == "active"
        ops, _, _ = writes(log, private, reads={reader.email: {private.id}})
        refused = run(ops.upload_files(writer, "docs", [Incoming("a.txt", b"new")], "replace", None, None))
        assert refused.files == [] and refused.skipped == [{"filename": "a.txt", "reason": "no_access"}]
        assert private.status == "active"
        ops, _, _ = writes(log, public, acts={reader.email: {public.id}})
        changed = run(ops.upload_files(writer, "docs", [Incoming("a.txt", b"new")], "replace", None, None))
        assert changed.files[0].record.filename == "docs/a.txt" and public.status == "deleted"
    owned = protected_file("owned", "docs/a.txt")
    ops, _, _ = writes(log, owned, acts={MIA.email: {owned.id}})
    result = run(ops.upload_files(as_writer(MIA), "docs", [Incoming("a.txt", b"new")], "replace", None, None))
    assert (result.files[0].record.filename, result.files[0].replaced, owned.status) == ("docs/a.txt", True, "deleted")


@pytest.mark.parametrize("action", ["delete", "edit", "share"])
def test_single_file_write_hides_unreadable_files_and_refuses_read_only_callers(log, action):
    def apply(ops, reader, row):
        writer = as_writer(reader)
        if action == "delete":
            return ops.delete_file(writer, row)
        if action == "edit":
            return run(ops.replace_file(writer, row, "# new", None))
        return ops.set_file_visibility(writer, row, "public")

    for reader in (OLGA, VIC):
        row = protected_file("one", "a.md", content_type="text/markdown")
        ops, _, _ = writes(log, row)
        assert rejected(lambda: apply(ops, reader, row)).reason == "missing"
        read_only, _, _ = writes(log, row, reads={reader.email: {row.id}})
        assert rejected(lambda: apply(read_only, reader, row)).reason == "forbidden"
        assert row.status == "active"
        if action != "share":
            public = protected_file("public", "a.md", visibility="public", content_type="text/markdown")
            allowed, _, _ = writes(log, public, acts={reader.email: {public.id}})
            apply(allowed, reader, public)
    owned = protected_file("owned", "a.md", content_type="text/markdown")
    ops, _, _ = writes(log, owned, acts={MIA.email: {owned.id}}, manages={MIA.email: {owned.id}})
    apply(ops, MIA, owned)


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
