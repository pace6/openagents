"""Exercise issue and board rules through the driving operations with memory ports."""

from dataclasses import dataclass

import pytest

from app.business.issues import (
    CARD_GAP, TEAM_BOARD, CardMove, IssueAuthor, IssueDraft, IssueOperations, IssueRejected, IssueViewer,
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


class Work:
    def __init__(self):
        self.committed = 0

    def open(self):
        self.wrote = False

    def write(self):
        self.wrote = True

    def commit(self):
        assert self.wrote
        self.committed += 1

    def rollback(self):
        self.wrote = False


class MemoryBoards:
    def __init__(self):
        self.boards = {}
        self.locked = []

    def get(self, board_id, *, lock=False):
        return self.boards.get(board_id)

    def name_in_use(self, name, *, exclude=None):
        return any(board.name.lower() == name.lower() for board in self.boards.values() if board.id != exclude)

    def create(self, name, creator):
        row = Board(str(len(self.boards) + 1), name, creator)
        self.boards[row.id] = row
        return row

    def lock_order(self, board):
        self.locked.append(board)

    def rename(self, board, name):
        board.name = name

    def delete(self, board):
        del self.boards[board.id]


class MemoryIssues:
    def __init__(self):
        self.issues = {}
        self.saved = []
        self.records = []

    def highest_number(self):
        return max((card.number for card in self.issues.values()), default=None)

    def share_workspace_key(self):
        pass

    def context(self, knowledge_ids, file_ids, viewer):
        return knowledge_ids, file_ids

    def create(self, number, author, draft, assignee_name, participants):
        card = Card(draft.title, number, draft.board)
        self.issues[card.id] = card
        return card

    def get(self, key, *, lock=False):
        return self.issues.get(key)

    def board_cards(self, board_id):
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


class MemorySignals:
    def __init__(self):
        self.signals = []

    def mentioned(self, issue, author):
        self.signals.append((issue.id, author.source))

    def status_changed(self, issue, author, status):
        self.signals.append((issue.id, issue.status, status))


@pytest.fixture
def ports():
    return Work(), MemoryIssues(), MemoryBoards(), MemorySignals()


def test_numbering_uses_the_highest_issue_across_boards(ports):
    work, issues, boards, signals = ports
    operations = IssueOperations(*ports)
    author = IssueAuthor("human:author@test", "Author")
    first = operations.open_issue(author, IssueDraft("First"), IssueViewer("author@test"))
    assert first.number == 1
    issues.issues["latest"] = Card("latest", 7, "another-board")
    next_issue = operations.open_issue(author, IssueDraft("Next", board=TEAM_BOARD), IssueViewer("author@test"))
    assert next_issue.number == 8
    assert next_issue.board_id is None
    assert work.committed == 2
    assert signals.signals == [("First", author.source), ("Next", author.source)]


def test_board_names_are_normalized_and_team_issues_is_reserved(ports):
    work, _, boards, _ = ports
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
    work, issues, boards, _ = ports
    operations = IssueOperations(*ports)
    author = IssueViewer("author@test")
    board = operations.create_board(author, "Shipping")
    a, b, other = Card("a", 2, board.id, kanban_position=20), Card("b", 5, board.id), Card("c", 7, "other", kanban_position=40)
    issues.issues = {c.id: c for c in (a, b, other)}
    with operations.lock_board_for_delete(board.id):
        assert operations.delete_board(author, board.id) == 2
    assert [(c.number, c.board_id, c.kanban_position) for c in (a, b, other)] == [(2, None, None), (5, None, None), (7, "other", 40)]
    assert issues.saved == ["a", "b"]
    assert boards.boards == {} and boards.locked == [board.id]
    assert work.committed == 2


def test_move_changes_lane_and_creates_a_gap_when_neighbors_are_adjacent(ports):
    work, issues, boards, signals = ports
    operations = IssueOperations(*ports)
    author = IssueAuthor("human:author@test", "Author")
    left = Card("left", 1, None, "verifying", 15)
    right = Card("right", 2, None, "verifying", 16)
    moving = Card("moving", 3, None, "open", 25)
    issues.issues = {c.id: c for c in (left, right, moving)}

    move = CardMove(TEAM_BOARD, "verifying", "right")
    with operations.reorder_issue(moving.id, move) as locked:
        operations.move_card(locked, author, move)
    assert [c.kanban_position for c in (left, moving, right)] == [CARD_GAP, 1536, 2 * CARD_GAP]
    assert moving.status == "verifying"
    assert issues.records == [(moving.id, author.source, "open → verifying", "status")]
    assert signals.signals == [(moving.id, "open", "verifying")]
    assert boards.locked == [TEAM_BOARD] and work.committed == 1
