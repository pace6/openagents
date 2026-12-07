"""Exercise issue and board rules through the driving operations with memory ports."""

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from app.business.issues import (
    CARD_GAP, TEAM_BOARD, CardMove, IssueAttachmentReader, IssueAuthor, IssueChange, IssueDraft,
    IssueFileFact, IssueKnowledgeFact, IssueOperations, IssueRejected, IssueViewer,
)


@dataclass
class Board:
    id: str
    name: str
    created_by: str


@dataclass
class Card:
    id: str
    number: int
    board_id: str | None
    status: str = "open"
    kanban_position: int | None = None
    created_by: str = "human:author@test"
    title: str = "Example"
    workspace_id: str = "workspace"


@dataclass
class File:
    id: str
    visibility: str


class Work:
    def __init__(self):
        self.committed = 0
        self.opened = 0
        self.rolled_back = 0

    def open(self):
        self.opened += 1
        self.wrote = False

    def write(self):
        self.wrote = True

    def commit(self):
        assert self.wrote
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1
        self.wrote = False


class MemoryBoards:
    def __init__(self, calls):
        self.boards = {}
        self.locked = []
        self.calls = calls

    def get(self, board_id, *, lock=False):
        if lock:
            self.calls.append(("board", board_id))
        return self.boards.get(board_id)

    def name_in_use(self, name, *, exclude=None):
        return any(board.name.lower() == name.lower() for board in self.boards.values() if board.id != exclude)

    def create(self, name, creator):
        row = Board(str(len(self.boards) + 1), name, creator)
        self.boards[row.id] = row
        return row

    def lock_order(self, board):
        self.locked.append(board)
        self.calls.append(("order", board))

    def rename(self, board, name):
        board.name = name

    def delete(self, board):
        del self.boards[board.id]


class MemoryIssues:
    def __init__(self, calls):
        self.issues = {}
        self.saved = []
        self.records = []
        self.calls = calls
        self.rooms = []

    def highest_number(self):
        return max((card.number for card in self.issues.values()), default=None)

    def share_workspace_key(self):
        self.calls.append("workspace")

    def create(self, number, author, draft, assignee_name, participants):
        card = Card(draft.title, number, draft.board)
        self.issues[card.id] = card
        return card

    def get(self, key, *, lock=False):
        if lock:
            self.calls.append(("issue", key))
        return self.issues.get(key)

    def board_cards(self, board_id):
        self.calls.append(("cards", board_id))
        return [card for card in self.issues.values() if card.board_id == board_id]

    def lane_ranks(self, issue, status):
        return sorted(((c.id, c.kanban_position) for c in self.board_cards(issue.board_id)
                       if c.id != issue.id and c.status == status), key=lambda pair: pair[1])

    def spread_lane(self, issue, status, positions):
        for id_, rank in positions:
            self.issues[id_].kanban_position = rank

    def append_comment(self, issue, author, text, kind):
        self.records.append((issue.id, author.source, text, kind))

    def save(self, issue):
        self.saved.append(issue.id)

    def linked_rooms(self, issue):
        return self.rooms

    def room_is_shared(self, issue, room):
        return False

    def delete(self, issue, retired_rooms, email):
        self.calls.append(("delete", issue.id, [room.name for room in retired_rooms], email))
        del self.issues[issue.id]


class MemorySignals:
    def __init__(self):
        self.signals = []

    def mentioned(self, issue, author):
        self.signals.append((issue.id, author.source))

    def status_changed(self, issue, author, status):
        self.signals.append((issue.id, issue.status, status))


class MemoryAttachments:
    def __init__(self):
        self.entries = {}
        self.records = {}
        self.shareable = set()
        self.checked = []
        self.promoted = []

    def knowledge(self, ids, reader):
        self.checked.append(("knowledge", reader))
        return [self.entries[id_] for id_ in ids if id_ in self.entries]

    def files(self, ids, reader):
        self.checked.append(("files", reader))
        return [self.records[id_] for id_ in ids if id_ in self.records]

    def may_share_file(self, file, reader):
        self.checked.append(("share", reader))
        return file.id in self.shareable

    def make_public(self, file):
        self.promoted.append(file.id)
        file.visibility = "public"


@dataclass
class Room:
    name: str
    status: str = "active"


class MemoryRooms:
    def __init__(self, calls):
        self.calls = calls
        self.by_name = {}

    def room(self, name):
        return self.by_name.get(name)

    def can_view_room(self, reader, name):
        return self.by_name[name].readable

    def retire(self, room):
        self.calls.append(("retire", room.name))
        room.status = "deleted"


class MemoryBridges:
    def __init__(self, calls):
        self.calls = calls

    def cancel_workflow(self, room):
        self.calls.append(("cancel", room.name))

    def expire_room_approvals(self, workspace, rooms, when):
        assert workspace == "workspace"
        self.calls.append(("expire", rooms))

    def dismiss_issue(self, workspace, issue, rooms):
        assert workspace == "workspace"
        self.calls.append(("dismiss", issue, rooms))


@pytest.fixture
def ports():
    calls = []
    rooms = MemoryRooms(calls)
    effects = MemoryBridges(calls)
    return (Work(), MemoryIssues(calls), MemoryBoards(calls), MemorySignals(), MemoryAttachments(),
            rooms, effects, rooms, effects, effects)


@pytest.mark.parametrize("scenario", ["missing", "deleted", "unreadable"])
def test_open_issue_checks_its_room_before_assignee_and_attachments(ports, scenario):
    work, _, _, _, _, rooms, *_ = ports
    if scenario != "missing":
        rooms.by_name["origin"] = SimpleNamespace(id="origin-id", name="origin", readable=False,
                                                  status="deleted" if scenario == "deleted" else "active")
    operations = IssueOperations(*ports)
    draft = IssueDraft("Issue", assignee="invalid", knowledge_ids=("missing",), room_name="origin")
    with pytest.raises(IssueRejected, match="Thread not found") as error:
        operations.open_issue(IssueAuthor("human:author@test", "Author"), draft, IssueAttachmentReader("machine"))
    assert error.value.reason == "missing"
    assert (work.opened, work.committed, work.rolled_back) == (1, 0, 1)


def test_numbering_uses_the_highest_issue_across_boards(ports):
    work, issues, _, signals, *_ = ports
    operations = IssueOperations(*ports)
    author = IssueAuthor("human:author@test", "Author")
    reader = IssueAttachmentReader("human", "author@test")
    first = operations.open_issue(author, IssueDraft("First"), reader)
    assert first.number == 1
    issues.issues["latest"] = Card("latest", 7, "another-board")
    next_issue = operations.open_issue(author, IssueDraft("Next", board=TEAM_BOARD), reader)
    assert next_issue.number == 8
    assert next_issue.board_id is None
    assert work.committed == 2
    assert signals.signals == [("First", author.source), ("Next", author.source)]


def test_board_names_are_normalized_and_team_issues_is_reserved(ports):
    work, _, boards, *_ = ports
    operations = IssueOperations(*ports)
    author = IssueViewer("AUTHOR@test")
    board = operations.create_board(author, "  Release \t notes  ")
    assert (board.name, board.created_by) == ("Release notes", "human:author@test")
    with pytest.raises(IssueRejected, match="A board with this name already exists"):
        operations.create_board(author, " team \t ISSUES ")
    with pytest.raises(IssueRejected, match="A board with this name already exists"):
        operations.create_board(author, "release  NOTES")
    assert operations.rename_board(author, board.id, " Release\t archive ").name == "Release archive"
    assert set(boards.boards) == {board.id}
    assert work.committed == 2


def test_board_delete_moves_only_its_cards_and_clears_ranks_in_one_commit(ports):
    work, issues, boards, *_ = ports
    operations = IssueOperations(*ports)
    author = IssueViewer("author@test")
    board = operations.create_board(author, "Shipping")
    a, b, other = Card("a", 2, board.id, kanban_position=20), Card("b", 5, board.id), Card("c", 7, "other", kanban_position=40)
    issues.issues = {c.id: c for c in (a, b, other)}
    assert operations.delete_board(author, board.id) == 2
    assert [(c.number, c.board_id, c.kanban_position) for c in (a, b, other)] == [(2, None, None), (5, None, None), (7, "other", 40)]
    assert issues.saved == ["a", "b"]
    assert boards.boards == {} and boards.locked == [board.id]
    assert work.opened == work.committed == 2
    assert issues.calls == [("order", board.id), ("board", board.id), ("cards", board.id)]


def test_board_delete_refusal_locks_order_without_moving_any_card(ports):
    work, issues, boards, *_ = ports
    board = boards.boards["board"] = Board("board", "Shipping", "human:author@test")
    card = issues.issues["card"] = Card("card", 1, board.id, kanban_position=35)

    with pytest.raises(IssueRejected, match="^Only the person who created this board or a workspace admin can change it$") as error:
        IssueOperations(*ports).delete_board(IssueViewer("other@test"), board.id)

    assert error.value.reason == "forbidden"
    assert issues.calls == [("order", board.id), ("board", board.id)]
    assert boards.boards == {board.id: board} and issues.saved == []
    assert (card.board_id, card.kanban_position) == (board.id, 35)
    assert (work.opened, work.rolled_back, work.committed) == (1, 1, 0)


def test_move_changes_lane_and_creates_a_gap_when_neighbors_are_adjacent(ports):
    work, issues, boards, signals, *_ = ports
    operations = IssueOperations(*ports)
    author = IssueAuthor("human:author@test", "Author")
    left = Card("left", 1, None, "verifying", 15)
    right = Card("right", 2, None, "verifying", 16)
    moving = Card("moving", 3, None, "open", 25)
    issues.issues = {c.id: c for c in (left, right, moving)}

    move = CardMove(TEAM_BOARD, "verifying", "right")
    assert operations.move_card(moving.id, author, move) is moving
    assert [c.kanban_position for c in (left, moving, right)] == [CARD_GAP, 1536, 2 * CARD_GAP]
    assert moving.status == "verifying"
    assert issues.records == [(moving.id, author.source, "open → verifying", "status")]
    assert signals.signals == [(moving.id, "open", "verifying")]
    assert boards.locked == [TEAM_BOARD] and work.opened == work.committed == 1
    assert issues.calls == ["workspace", ("order", TEAM_BOARD), ("issue", moving.id), ("cards", None)]


@pytest.mark.parametrize("kind", ["knowledge", "file"])
@pytest.mark.parametrize("fact", ["missing", "inactive", "unreadable"])
def test_issue_open_refuses_missing_inactive_or_unreadable_attachments(ports, kind, fact):
    work, issues, _, signals, attachments, *_ = ports
    reader = IssueAttachmentReader("human", "author@test")
    author = IssueAuthor("human:author@test", "Author")
    if fact != "missing":
        attachments.entries["selected"] = IssueKnowledgeFact("selected", fact != "inactive", False)
        attachments.records["selected"] = IssueFileFact(File("selected", "private"), fact != "inactive", False)
    selection = {"knowledge_ids" if kind == "knowledge" else "file_ids": ("selected",)}
    with pytest.raises(IssueRejected, match=f"^Selected {kind} is unavailable$") as error:
        IssueOperations(*ports).open_issue(author, IssueDraft("Issue", **selection), reader)
    assert error.value.reason == "missing"
    assert attachments.checked == [(kind if kind == "knowledge" else "files", reader)]
    assert attachments.promoted == [] and issues.issues == {} and signals.signals == []
    assert work.opened == work.rolled_back == 1 and work.committed == 0


def test_issue_attachment_refusals_check_knowledge_then_file_readability_then_sharing(ports):
    work, issues, _, _, attachments, *_ = ports
    reader = IssueAttachmentReader("human", "author@test")
    author = IssueAuthor("human:author@test", "Author")
    attachments.records["private"] = IssueFileFact(File("private", "private"), True, True)
    operations = IssueOperations(*ports)

    with pytest.raises(IssueRejected, match="^Selected knowledge is unavailable$"):
        operations.open_issue(author, IssueDraft("Issue", knowledge_ids=("missing",), file_ids=("private",)), reader)
    with pytest.raises(IssueRejected, match="^Selected file is unavailable$"):
        operations.open_issue(author, IssueDraft("Issue", file_ids=("private", "missing")), reader)
    with pytest.raises(IssueRejected, match="^You cannot share this attachment with the issue$") as error:
        operations.open_issue(author, IssueDraft("Issue", file_ids=("private",)), reader)
    assert error.value.reason == "forbidden"
    assert attachments.checked == [("knowledge", reader), ("files", reader), ("files", reader), ("share", reader)]
    assert attachments.promoted == [] and issues.issues == {} and work.committed == 0


@pytest.mark.parametrize("visible", ["public", "workspace", "team"])
def test_issue_update_stages_private_file_sharing_and_leaves_visible_file_alone(ports, visible):
    work, issues, _, _, attachments, *_ = ports
    reader = IssueAttachmentReader("human", "author@test")
    author = IssueAuthor("human:author@test", "Author")
    issue = issues.issues["issue"] = Card("issue", 1, None)
    attachments.records = {
        "visible": IssueFileFact(File("visible", visible), True, True),
        "private": IssueFileFact(File("private", "private"), True, True),
    }
    attachments.shareable.add("private")
    change = IssueChange(frozenset({"board_id", "file_ids", "title"}), board_id=TEAM_BOARD,
                         file_ids=["visible", "private", "visible"], title="Updated")

    result = IssueOperations(*ports).update_issue(issue.id, author, IssueViewer("author@test"), change, reader)

    assert result is issue and issue.title == "Updated"
    assert issue.file_ids == ["visible", "private"]
    assert attachments.checked == [("files", reader), ("share", reader)]
    assert attachments.promoted == ["private"] and attachments.records["private"].file.visibility == "public"
    assert attachments.records["visible"].file.visibility == visible
    assert issues.calls == ["workspace", ("order", TEAM_BOARD), ("issue", issue.id)]
    assert work.opened == work.committed == 1


def test_lookup_and_board_conflicts_precede_invalid_author_and_do_not_commit(ports):
    work, issues, _, _, *_ = ports
    operations = IssueOperations(*ports)
    change = IssueChange(frozenset({"title"}), title="Updated")
    with pytest.raises(IssueRejected, match="^Issue not found$") as missing:
        operations.update_issue("missing", None, IssueViewer(), change, None)
    assert missing.value.reason == "missing"
    issue = issues.issues["issue"] = Card("issue", 1, None)
    with pytest.raises(IssueRejected, match="^Source must identify a human or agent$") as invalid:
        operations.update_issue(issue.id, None, IssueViewer(), change, None)
    assert invalid.value.reason == "invalid"
    with pytest.raises(IssueRejected, match="^The issue has moved to another board$") as conflict:
        operations.move_card(issue.id, None, CardMove("stale", "open", None))
    assert conflict.value.reason == "conflict"
    assert issues.saved == [] and work.opened == work.rolled_back == 3 and work.committed == 0


def test_issue_delete_locks_and_stages_room_and_bridge_writes_in_one_call(ports):
    work, issues, _, _, *_ = ports
    issue = issues.issues["issue"] = Card("issue", 1, None)
    work_room, other_room = Room("issue-work-1"), Room("other")
    issues.rooms = [work_room, other_room]
    IssueOperations(*ports).delete_issue(issue.id, IssueViewer("author@test"))
    assert issues.calls == [
        ("issue", issue.id), ("retire", work_room.name), ("cancel", work_room.name),
        ("expire", [work_room.name]), ("dismiss", issue.id, [work_room.name]),
        ("delete", issue.id, [work_room.name], "author@test"),
    ]
    assert work_room.status == "deleted" and other_room.status == "active"
    assert issues.issues == {} and work.opened == work.committed == 1


def test_issue_delete_without_retired_rooms_dismisses_notifications_but_does_not_expire_approvals(ports):
    work, issues, _, _, *_ = ports
    issue = issues.issues["issue"] = Card("issue", 1, None)
    room = Room("ordinary-room")
    issues.rooms = [room]

    IssueOperations(*ports).delete_issue(issue.id, IssueViewer("author@test"))

    assert issues.calls == [("issue", issue.id), ("dismiss", issue.id, []), ("delete", issue.id, [], "author@test")]
    assert room.status == "active" and issues.issues == {}
    assert work.opened == work.committed == 1


def test_issue_delete_refusal_rolls_back_without_staging_any_changes(ports):
    work, issues, _, _, *_ = ports
    issue = issues.issues["issue"] = Card("issue", 1, None)
    room = Room("issue-work-1")
    issues.rooms = [room]

    with pytest.raises(IssueRejected, match="^Only the person who opened this issue or a workspace admin can delete it$") as error:
        IssueOperations(*ports).delete_issue(issue.id, IssueViewer("other@test"))

    assert error.value.reason == "forbidden"
    assert issues.calls == [("issue", issue.id)]
    assert room.status == "active" and issues.issues == {issue.id: issue}
    assert (work.opened, work.rolled_back, work.committed) == (1, 1, 0)
