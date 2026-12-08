"""Exercise the Files read decisions through the driving operations with memory ports."""

from datetime import datetime, timedelta, timezone

import pytest

from app.business.files import (
    MAX_ATTACHED_FILES, AgentReader, BrowseQuery, BrowsedFile, FileQuery, FileReads, FileRejected, MachineReader, OpenedFile,
    PersonReader, RightFact, RoomAudience, StorageUsage, reader_of,
)

from tests.fakes.files import File, MemoryAccess, MemoryContent, MemoryRecords, name_of

ALICE = PersonReader("alice@test", "member")
BOB = PersonReader("bob@test", "member")
MACHINE = MachineReader()


@pytest.fixture
def calls():
    return []


def reads(calls, *files, **access):
    access = MemoryAccess(calls, **access)
    records = MemoryRecords(calls, *files, access=access)
    content = MemoryContent(calls, {file.storage_key: f"bytes of {file.id}".encode() for file in files})
    return FileReads(records, content, access, lambda: 100), access


def held_in(calls, op):
    return [c[1] for c in calls if c[0] == op]


# -- visibility metadata -------------------------------------------------------

def test_a_page_carries_the_access_metadata_of_its_rows_for_the_reader_it_was_read_for(calls):
    files, _ = reads(calls, File("a", visibility="public"), File("b", visibility="team", size=4))

    page = files.list_files(ALICE, FileQuery(limit=1))

    assert [f.id for f in page.files] == ["a"]
    assert page.total == 2
    assert page.metadata == {"a": {"owner": None, "owner_label": None, "visibility": "public",
                                    "effective_visibility": "public", "can_manage": False}}
    assert page.storage == StorageUsage(7, 0)
    (held,) = held_in(calls, "hold")
    assert held_in(calls, "page") == [held]
    assert held_in(calls, "metadata") == [held]


def test_a_later_page_does_not_report_storage(calls):
    files, _ = reads(calls, File("a"))

    assert files.list_files(ALICE, FileQuery(offset=1)).storage is None


def test_a_browse_asks_metadata_only_for_the_files_on_its_page(calls):
    files, _ = reads(calls, File("a", visibility="public", filename="docs/a.txt"), File("b", visibility="public", filename="b.txt"),
                     File("c", visibility="public", filename="c.txt"))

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
    with opened.open((0, 1)) as stream:
        assert stream.read() == b"by"


def test_read_file_refuses_a_reader_who_may_not_read_it(calls):
    files, _ = reads(calls, File("a"))

    with pytest.raises(FileRejected) as refused:
        files.read_file(BOB, files.locate("a"))

    assert (refused.value.reason, refused.value.message) == ("forbidden", "No access to this file")
    assert not held_in(calls, "file_metadata")


def test_read_file_with_details_gives_the_metadata_for_the_reader_that_decided(calls):
    files, _ = reads(calls, File("a", visibility="public"))

    opened = files.read_file(ALICE, files.locate("a"), details=True)

    assert opened.metadata == {"owner": None, "owner_label": None, "visibility": "public",
                               "effective_visibility": "public", "can_manage": False}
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
    assert held_in(calls, "right") == [bot.reader] * 2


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
    with pytest.raises(FileRejected) as missing:
        files.post_attachments("bot", None, ["unknown"], room=object(), reader_address=None)
    assert refused.value.message.replace('"x"', '"unknown"') == missing.value.message


def test_a_bot_attaches_private_files_only_if_everyone_in_the_room_can_read_them(calls):
    pay = File("private", "Reports/salary.md", owner="human:alice@test", visibility="private")
    report = File("report", "Reports/q3.md", visibility="public")
    files, access = reads(calls, pay, report, rights={("bot", pay.id, "read"): RightFact(True, True)})
    room = object()
    assert files.post_attachments("bot", ALICE.email, [report.filename], room, None) == [report]
    with pytest.raises(FileRejected, match="salary.md is not public") as public_refusal:
        files.post_attachments("bot", ALICE.email, [pay.id], room, None)
    assert public_refusal.value.reason == "forbidden"
    access.audience = RoomAudience(False, (ALICE,))
    assert files.post_attachments("bot", ALICE.email, [pay.id], room, None) == [pay]
    access.audience = RoomAudience(False, (ALICE, BOB))
    with pytest.raises(FileRejected, match="1 of its people could not open it") as private_refusal:
        files.post_attachments("bot", ALICE.email, [pay.id], room, None)
    assert private_refusal.value.reason == "forbidden"


def test_a_bot_cannot_post_a_file_over_the_files_size_limit(calls):
    large = File("large", "Reports/big.md", visibility="public", size=101)
    files, _ = reads(calls, large)
    with pytest.raises(FileRejected, match=r"Reports/big.md: File too large") as refused:
        files.post_attachments("bot", None, [large.id], room=object(), reader_address=None)
    assert refused.value.reason == "invalid"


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
    files, _ = reads(calls, File("p", visibility="public", filename="p.png", content_type="image/png"),
                     File("d", visibility="public", filename="d.md", content_type="text/markdown"))

    from app.business.file_types import KIND_GROUPS, kind_for
    from app.business.files import BrowseQuery
    browsed = files.browse(ALICE, BrowseQuery())

    assert {f.file.id: (f.kind, f.group) for f in browsed.files} == {
        f.file.id: (kind_for(f.file.filename, f.file.content_type),
                    KIND_GROUPS[kind_for(f.file.filename, f.file.content_type)]) for f in browsed.files}
    assert set(BrowsedFile.__dataclass_fields__) == {"file", "relative"}


def test_a_browsed_folders_name_depth_and_path_follow_its_base_and_relative_path(calls):
    files, _ = reads(calls, File("a", visibility="public", filename="Plans/2026/q1/a.md"), File("b", visibility="public", filename="Top/b.md"))

    from app.business.files import BrowsedFolder, BrowseQuery
    browsed = files.browse(ALICE, BrowseQuery(path="Plans", recursive=True))
    at_root = files.browse(ALICE, BrowseQuery())

    assert [(f.name, f.path, f.relative_path, f.depth) for f in browsed.folders] == [
        ("2026", "Plans/2026", "2026", 0), ("q1", "Plans/2026/q1", "2026/q1", 1)]
    assert [(f.name, f.path, f.relative_path, f.depth) for f in at_root.folders] == [
        ("Plans", "Plans", "Plans", 0), ("Top", "Top", "Top", 0)]
    assert set(BrowsedFolder.__dataclass_fields__) == {
        "base", "relative_path", "file_count", "folder_count", "total_count"}


BROWSE_TREE = (
    ("docs/report.pdf", "application/pdf", 300),
    ("docs/notes.md", "text/markdown", 40),
    ("docs/deep/data.csv", "text/csv", 120),
    ("media/shot.png", "image/png", 900),
    ("media/clip.mp4", "video/mp4", 5000),
    ("top.txt", "text/plain", 10),
    ("empty/.keep", "application/octet-stream", 0),
)


def browse_tree(calls, entries=BROWSE_TREE):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    records = [File(str(i), name, visibility="public", content_type=kind, size=size,
                    created_at=start + timedelta(minutes=i))
               for i, (name, kind, size) in enumerate(entries)]
    files, _ = reads(calls, *records)
    return files


def test_browse_counts_one_level_then_expands_the_selected_folder(calls):
    files = browse_tree(calls)
    top = files.browse(MACHINE, BrowseQuery())
    assert [(f.path, f.file_count, f.folder_count, f.total_count) for f in top.folders] == [
        ("docs", 2, 1, 3), ("empty", 0, 0, 0), ("media", 2, 0, 2)]
    assert top.folders[0].name == "docs"
    assert [f.relative for f in top.files] == ["top.txt"] and top.total == 1

    docs = files.browse(MACHINE, BrowseQuery(path="docs"))
    assert docs.path == "docs"
    (subfolder,) = docs.folders
    assert (subfolder.path, subfolder.relative_path, subfolder.depth) == ("docs/deep", "deep", 0)
    assert [(f.relative, f.kind, f.group) for f in docs.files] == [
        ("notes.md", "markdown", "documents"), ("report.pdf", "pdf", "documents")]
    empty = files.browse(MACHINE, BrowseQuery(path="empty"))
    assert empty.files == [] and empty.total == 0


def test_recursive_browse_returns_every_descendant_and_relative_names(calls):
    files = browse_tree(calls)
    top = files.browse(MACHINE, BrowseQuery(recursive=True))
    assert [(f.path, f.depth) for f in top.folders] == [
        ("docs", 0), ("docs/deep", 1), ("empty", 0), ("media", 0)]
    assert {f.relative for f in top.files} == {name for name, _, _ in BROWSE_TREE if name != "empty/.keep"}
    assert top.total == 6
    docs = files.browse(MACHINE, BrowseQuery(path="docs", recursive=True))
    assert {f.relative for f in docs.files} == {"report.pdf", "notes.md", "deep/data.csv"}
    assert {f.file.filename for f in docs.files} == {"docs/report.pdf", "docs/notes.md", "docs/deep/data.csv"}


def test_browse_can_select_only_folders_or_only_files(calls):
    files = browse_tree(calls)
    selected = files.browse(MACHINE, BrowseQuery(include="files"))
    assert selected.folders == [] and [f.relative for f in selected.files] == ["top.txt"]
    folders = files.browse(MACHINE, BrowseQuery(include="folders"))
    assert folders.folders and folders.files == [] and folders.total == 0


def test_browse_matches_file_paths_and_only_a_folders_own_name(calls):
    files = browse_tree(calls)
    for query in (BrowseQuery(recursive=True, q="report"), BrowseQuery(recursive=True, q="REPORT")):
        found = files.browse(MACHINE, query)
        assert found.folders == [] and [f.relative for f in found.files] == ["docs/report.pdf"] and found.total == 1
    deep = files.browse(MACHINE, BrowseQuery(recursive=True, q="deep"))
    assert [f.path for f in deep.folders] == ["docs/deep"]
    assert [f.relative for f in deep.files] == ["docs/deep/data.csv"]
    docs = files.browse(MACHINE, BrowseQuery(recursive=True, q="docs", type_group="documents"))
    assert docs.total == 2 and docs.type_counts == {"documents": 2, "sheets": 1}

    literal = browse_tree(calls, (("logs/100%_done.txt", "text/plain", 10), ("logs/other.txt", "text/plain", 10)))
    found = literal.browse(MACHINE, BrowseQuery(recursive=True, q="100%_"))
    assert [f.relative for f in found.files] == ["logs/100%_done.txt"]


def test_browse_type_counts_apply_path_and_depth_before_the_type_filter(calls):
    files = browse_tree(calls)
    counts = {"documents": 3, "sheets": 1, "images": 1, "video": 1}
    assert files.browse(MACHINE, BrowseQuery(recursive=True)).type_counts == counts
    images = files.browse(MACHINE, BrowseQuery(recursive=True, type_group="images"))
    assert images.total == 1 and [f.relative for f in images.files] == ["media/shot.png"]
    assert images.type_counts == counts
    assert files.browse(MACHINE, BrowseQuery(path="media")).type_counts == {"images": 1, "video": 1}
    assert files.browse(MACHINE, BrowseQuery(path="docs")).type_counts == {"documents": 2}
    assert files.browse(MACHINE, BrowseQuery(path="docs", recursive=True)).type_counts == {"documents": 2, "sheets": 1}


def test_browse_sorts_by_name_size_or_time_before_paging(calls):
    files = browse_tree(calls)
    names = files.browse(MACHINE, BrowseQuery(path="docs", recursive=True))
    assert [f.relative for f in names.files] == ["deep/data.csv", "notes.md", "report.pdf"]
    biggest = files.browse(MACHINE, BrowseQuery(recursive=True, sort="size"))
    assert [f.file.size for f in biggest.files] == [5000, 900, 300, 120, 40, 10]
    smallest = files.browse(MACHINE, BrowseQuery(recursive=True, sort="size", order="asc"))
    assert [f.file.size for f in smallest.files] == [10, 40, 120, 300, 900, 5000]
    latest = files.browse(MACHINE, BrowseQuery(recursive=True, sort="recent"))
    assert [f.relative for f in latest.files] == [
        "top.txt", "media/clip.mp4", "media/shot.png", "docs/deep/data.csv", "docs/notes.md", "docs/report.pdf"]
    seen = []
    for offset in (0, 2, 4, 6):
        page = files.browse(MACHINE, BrowseQuery(recursive=True, limit=2, offset=offset))
        assert page.total == 6
        seen.extend(f.relative for f in page.files)
    assert len(seen) == len(set(seen)) == 6


def test_browse_can_read_a_folder_larger_than_the_default_flat_page(calls):
    files = browse_tree(calls, [(f"bulk/file-{i:03d}.txt", "text/plain", 10) for i in range(60)])
    assert len(files.list_files(MACHINE, FileQuery()).files) == 50
    browsed = files.browse(MACHINE, BrowseQuery(path="bulk", limit=500))
    assert browsed.total == len(browsed.files) == 60
    (folder,) = files.browse(MACHINE, BrowseQuery()).folders
    assert folder.file_count == folder.total_count == 60
