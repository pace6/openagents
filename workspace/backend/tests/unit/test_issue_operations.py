"""Exercise issue and board rules through the driving operations with memory ports."""

from datetime import date
from types import SimpleNamespace

import pytest

from app.business.access import Principal
from app.business.issues import (
    CARD_GAP, TEAM_BOARD, BotIssueChange, BotIssueDraft, CardMove, IssueAuthor, IssueChange,
    IssueDraft, IssueFileFact, IssueKnowledgeFact, IssueOperations, IssueRejected, IssueViewer,
)


from tests.fakes.issues import (
    Board, Card, File, MemoryAttachments, MemoryBoards, MemoryBridges, MemoryIssues, MemoryRooms, MemorySignals,
    MemoryWork, Room, issue_agents,
)
from tests.unit.shared_facts import MemoryAccess as SharedMemoryAccess


def issue_reader(kind, email=None, role=None):
    return Principal(kind, email=email, role=role)


@pytest.fixture
def ports():
    calls = []
    rooms = MemoryRooms(calls)
    effects = MemoryBridges(calls)
    issues = MemoryIssues(calls)
    return (MemoryWork(), issues, MemoryBoards(calls), MemorySignals(), MemoryAttachments(),
            rooms, effects, SharedMemoryAccess(), effects, effects, issue_agents(issues))


@pytest.mark.parametrize("scenario", ["missing", "deleted", "unreadable"])
def test_open_issue_checks_its_room_before_assignee_and_attachments(ports, scenario):
    work, _, _, _, _, rooms, *_ = ports
    if scenario != "missing":
        rooms.by_name["origin"] = SimpleNamespace(id="origin-id", name="origin",
                                                  status="deleted" if scenario == "deleted" else "active")
    operations = IssueOperations(*ports)
    draft = IssueDraft("Issue", assignee="invalid", knowledge_ids=("missing",), room_name="origin")
    # The reader is given no view of "origin", so an existing active room is unreadable to them.
    with pytest.raises(IssueRejected, match="Thread not found") as error:
        operations.open_issue(IssueAuthor("human:author@test", "Author"), draft, Principal("human", email="author@test"))
    assert error.value.reason == "missing"
    assert (work.opened, work.committed, work.rolled_back) == (1, 0, 1)


def test_numbering_uses_the_highest_issue_across_boards(ports):
    work, issues, _, signals, *_ = ports
    operations = IssueOperations(*ports)
    author = IssueAuthor("human:author@test", "Author")
    reader = issue_reader("human", "author@test")
    first = operations.open_issue(author, IssueDraft("First"), reader)
    assert first.number == 1
    issues.issues["latest"] = Card("latest", 7, "another-board")
    next_issue = operations.open_issue(author, IssueDraft("First", board=TEAM_BOARD), reader)
    assert next_issue.number == 8
    assert next_issue.board_id is None
    assert work.committed == 2
    assert first.id != next_issue.id
    assert signals.signals == [(first.id, author.source), (next_issue.id, author.source)]


def test_number_allocation_keeps_the_unit_of_work_open_through_insert(ports, monkeypatch):
    """The insert still owns the unit of work used to read the next number."""
    work, issues, *_ = ports
    issues.issues["existing"] = Card("existing", 1, None, title="Existing")
    insert = issues.create

    def insert_before_commit(*args):
        assert work.committed == 0
        return insert(*args)

    monkeypatch.setattr(issues, "create", insert_before_commit)
    author = IssueAuthor("human:creator@issue.test", "Creator")
    reader = issue_reader("human", "creator@issue.test")

    created = IssueOperations(*ports).open_issue(author, IssueDraft("First new"), reader)

    assert (created.number, created.title) == (2, "First new")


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
    assert issues.calls == ["workspace", ("order", TEAM_BOARD), ("issue", moving.id)]


@pytest.mark.parametrize("kind", ["knowledge", "file"])
@pytest.mark.parametrize("fact", ["missing", "inactive", "unreadable"])
def test_issue_open_refuses_missing_inactive_or_unreadable_attachments(ports, kind, fact):
    work, issues, _, signals, attachments, *_ = ports
    reader = issue_reader("human", "author@test")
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
    reader = issue_reader("human", "author@test")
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


def test_issue_insert_failure_rolls_back_the_staged_attachment_publication(ports, monkeypatch):
    work, issues, _, _, attachments, *_ = ports
    file = File("spec", "private")
    attachments.records["spec"] = IssueFileFact(file, True, True)
    attachments.shareable.add("spec")
    monkeypatch.setattr(attachments, "make_public", lambda selected: work.stage((selected, "public")))

    def refuse_insert(*_):
        raise RuntimeError("refused issue insert")

    monkeypatch.setattr(issues, "create", refuse_insert)
    reader = issue_reader("human", "mia@issue.test", "member")
    author = IssueAuthor("human:mia@issue.test", "Mia")

    with pytest.raises(RuntimeError, match="refused issue insert"):
        IssueOperations(*ports).open_issue(author, IssueDraft("Spec review", file_ids=("spec",)), reader)

    assert work.rollbacks == [[(file, "public")]] and work.commits == [] and issues.issues == {}


@pytest.mark.parametrize("visible", ["public", "workspace", "team"])
def test_issue_update_stages_private_file_sharing_and_leaves_visible_file_alone(ports, visible):
    work, issues, _, _, attachments, *_ = ports
    reader = issue_reader("human", "author@test")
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
    issues.room_links[issue.id] = [work_room, other_room]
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
    issues.room_links[issue.id] = [room]

    IssueOperations(*ports).delete_issue(issue.id, IssueViewer("author@test"))

    assert issues.calls == [("issue", issue.id), ("dismiss", issue.id, []), ("delete", issue.id, [], "author@test")]
    assert room.status == "active" and issues.issues == {}
    assert work.opened == work.committed == 1


def test_issue_delete_keeps_a_shared_work_room_by_channel_id(ports):
    work, issues, _, _, *_ = ports
    retiring = Card("retiring", 1, None)
    keeping = Card("keeping", 2, None)
    issues.issues = {row.id: row for row in (retiring, keeping)}
    room = Room("issue-work-shared")
    issues.room_links[retiring.id] = [room]
    issues.room_links[keeping.id] = [
        SimpleNamespace(id=room.id, name="different snapshot", status="active", workspace_id="workspace"),
    ]
    IssueOperations(*ports).delete_issue(retiring.id, IssueViewer("admin@test", admin=True))
    assert room.status == "active"
    assert issues.calls == [
        ("issue", retiring.id), ("dismiss", retiring.id, []), ("delete", retiring.id, [], "admin@test"),
    ]
    assert work.committed == 1


def test_issue_delete_refusal_rolls_back_without_staging_any_changes(ports):
    work, issues, _, _, *_ = ports
    issue = issues.issues["issue"] = Card("issue", 1, None)
    room = Room("issue-work-1")
    issues.room_links[issue.id] = [room]

    with pytest.raises(IssueRejected, match="^Only the person who opened this issue or a workspace admin can delete it$") as error:
        IssueOperations(*ports).delete_issue(issue.id, IssueViewer("other@test"))

    assert error.value.reason == "forbidden"
    assert issues.calls == [("issue", issue.id)]
    assert room.status == "active" and issues.issues == {issue.id: issue}
    assert (work.opened, work.rolled_back, work.committed) == (1, 1, 0)


@pytest.mark.parametrize("move", [False, True], ids=["edit", "move"])
def test_issue_status_records_the_author_and_each_transition_including_reopen(ports, move):
    work, issues, _, signals, *_ = ports
    issue = issues.issues["card"] = Card("card", 1, None)
    operations = IssueOperations(*ports)
    author = IssueAuthor("human:bob@test", "Bob")
    statuses = ("open", "in_progress", "closed", "open", "paused", "verifying")
    for status in statuses[1:]:
        if move:
            updated = operations.move_card(issue.id, author, CardMove(TEAM_BOARD, status, None))
        else:
            change = IssueChange(frozenset({"status"}), status=status)
            updated = operations.update_issue(issue.id, author, IssueViewer(), change, None)
        assert updated.status == status
    pairs = list(zip(statuses, statuses[1:]))
    assert issues.records == [(issue.id, author.source, f"{old} → {status}", "status") for old, status in pairs]
    assert signals.signals == [(issue.id, old, status) for old, status in pairs]
    assert work.committed == len(pairs) and issue.closed_at is None


def test_board_moves_create_activity_and_reset_rank_when_the_board_changes(ports):
    work, issues, _, _, *_ = ports
    operations = IssueOperations(*ports)
    author = IssueAuthor("human:author@test", "Author")
    issue = issues.issues["card"] = Card("card", 1, None, kanban_position=5)
    board = operations.create_board(IssueViewer("author@test"), "Marketing")
    for destination, label in ((board.id, "Marketing"), (TEAM_BOARD, "Team issues")):
        issue.kanban_position = 5
        change = IssueChange(frozenset({"board_id"}), board_id=destination)
        assert operations.update_issue(issue.id, author, IssueViewer("author@test"), change, None) is issue
        assert issue.board_id == (None if destination == TEAM_BOARD else destination)
        assert issue.kanban_position is None
        assert issues.records[-1] == (issue.id, author.source, f"moved this issue to {label}", "activity")
    assert work.committed == 3


@pytest.mark.parametrize("board_id, status, change, expected", [
    pytest.param(None, "open", BotIssueChange("", "", "", "Sales", "", False), ("sales", "open"), id="custom-board"),
    pytest.param("sales", "open", BotIssueChange("", "", "closed", "", "", False), ("sales", "closed"), id="status"),
    pytest.param("sales", "closed", BotIssueChange("", "", "", "Team issues", "", False), (None, "closed"), id="team-board"),
])
def test_bot_board_and_status_changes_clear_the_rank(ports, board_id, status, change, expected):
    """A bot edit clears rank when it changes the board or the lane."""
    _, issues, boards, *_ = ports
    boards.boards["sales"] = Board("sales", "Sales", "human:mia@acme.test")
    card = issues.issues["call"] = Card("call", 1, board_id, status, 1024, title="Call back")

    IssueOperations(*ports).bot_update_issue("agent-alpha", "", card.number, change)

    assert (card.board_id, card.status, card.kanban_position) == (*expected, None)


@pytest.mark.parametrize("bot", [False, True], ids=["web", "bot"])
def test_board_change_refuses_a_destination_deleted_before_its_lock(ports, monkeypatch, bot):
    """A board change that loses the order lock race keeps the original board and rank."""
    _, issues, boards, *_ = ports
    sales = boards.boards["sales"] = Board("sales", "Sales", "human:mia@acme.test")
    card = issues.issues["lead"] = Card("lead", 1, None, kanban_position=1024, title="Lead")
    operations = IssueOperations(*ports)
    lock_order = boards.lock_order

    def lock_after_delete(board_id):
        assert board_id == sales.id
        boards.delete(sales)
        lock_order(board_id)

    monkeypatch.setattr(boards, "lock_order", lock_after_delete)
    with pytest.raises(IssueRejected, match="was deleted" if bot else "Issue board not found") as refusal:
        if bot:
            operations.bot_update_issue("agent-alpha", "", card.number, BotIssueChange("", "", "", "Sales", "", False))
        else:
            change = IssueChange(frozenset({"board_id"}), board_id=sales.id)
            operations.update_issue(card.id, IssueAuthor("human:mia@acme.test", "Mia"), IssueViewer("mia@acme.test"),
                                    change, None)

    assert refusal.value.reason == "missing"
    assert card.board_id is None
    assert card.kanban_position is not None


def test_board_management_allows_the_creator_and_admin_only(ports):
    _, _, boards, *_ = ports
    operations = IssueOperations(*ports)
    owner = IssueViewer("author@test")
    board = operations.create_board(owner, "Shipping")
    with pytest.raises(IssueRejected, match="Only the person who created this board or a workspace admin"):
        operations.rename_board(IssueViewer("other@test"), board.id, "Private")
    assert board.name == "Shipping"
    assert operations.rename_board(owner, board.id, "Owned").name == "Owned"
    admin = IssueViewer("other@test", admin=True)
    assert operations.rename_board(admin, board.id, "Archived").name == "Archived"
    operations.delete_board(admin, board.id)
    assert boards.boards == {}


def test_repeated_card_inserts_keep_order_and_reject_a_foreign_anchor(ports):
    work, issues, _, _, *_ = ports
    operations = IssueOperations(*ports)
    author = IssueAuthor("human:author@test", "Author")
    cards = [Card(f"card-{index}", index, None) for index in range(1, 16)]
    issues.issues = {card.id: card for card in cards}
    foreign = issues.issues["foreign"] = Card("foreign", 16, "other-board", "verifying")
    for card in cards[2:]:
        operations.move_card(card.id, author, CardMove(TEAM_BOARD, "open", cards[0].id))
    at_team = sorted(cards, key=lambda card: card.kanban_position if card.kanban_position is not None else -card.number * CARD_GAP)
    assert at_team == [cards[1], *cards[2:], cards[0]]
    prior = (cards[0].board_id, cards[0].status, cards[0].kanban_position)
    with pytest.raises(IssueRejected, match="The destination card is no longer in this column"):
        operations.move_card(cards[0].id, author, CardMove(TEAM_BOARD, "verifying", foreign.id))
    assert (cards[0].board_id, cards[0].status, cards[0].kanban_position) == prior
    assert work.committed == 13 and work.rolled_back == 1


def test_reopened_card_appends_after_existing_open_cards(ports):
    work, issues, _, _, *_ = ports
    left = Card("first", 1, None, "open", 100)
    right = Card("last", 2, None, "open", 125)
    reopening = Card("closed", 3, None, "closed", -50)
    issues.issues = {card.id: card for card in (left, right, reopening)}
    IssueOperations(*ports).move_card(reopening.id, IssueAuthor("human:author@test", "Author"),
                                      CardMove(TEAM_BOARD, "open", None))
    assert reopening.status == "open"
    assert (left.kanban_position, right.kanban_position, reopening.kanban_position) == (100, 125, 125 + CARD_GAP)
    assert work.committed == 1


@pytest.mark.parametrize("board_id", [None, "sales"], ids=["team-board", "custom-board"])
def test_move_into_an_empty_lane_gives_the_card_a_rank(ports, board_id):
    """Moving the only open card on its board gives it a stored position."""
    _, issues, boards, *_ = ports
    author = IssueAuthor("human:mia@acme.test", "Mia")
    boards.boards["sales"] = Board("sales", "Sales", author.source)
    card = issues.issues["estimate"] = Card("estimate", 1, board_id, title="Estimate", created_by=author.source)

    IssueOperations(*ports).move_card(card.id, author, CardMove(board_id or TEAM_BOARD, "open", None))

    assert card.kanban_position is not None
    if board_id is None:
        assert card.kanban_position == CARD_GAP


def test_changing_labels_adds_one_issue_history_row(ports):
    """The Release label edit contributes one row to the issue's history."""
    _, issues, *_ = ports
    member = IssueAuthor("human:member@issue.test", "Member")
    card = issues.issues["card"] = Card("card", 1, None, title="100%_ready", created_by=member.source)
    change = IssueChange(frozenset({"labels"}), labels=["Release"])

    IssueOperations(*ports).update_issue(card.id, member, IssueViewer("member@issue.test"), change, None)

    assert len(issues.records) == 1


def test_issue_assignment_allows_human_handoff_and_correcting_a_legacy_agent_assignment(ports):
    work, issues, _, signals, *_ = ports
    operations = IssueOperations(*ports)
    owner = IssueAuthor("human:author@test", "Author")
    ben = IssueAuthor("human:ben@test", "Ben")
    issue = issues.issues["card"] = Card("card", 1, None, created_by=owner.source)
    issues.members = {"ben@test": SimpleNamespace(email="ben@test", display_name="Ben"),
                      "author@test": SimpleNamespace(email="author@test", display_name="Author")}
    issues.agents["agent-alpha"] = SimpleNamespace(owner_email="ben@test")
    operations.update_issue(issue.id, owner, IssueViewer("author@test"),
                            IssueChange(frozenset({"assignee", "labels", "status"}), assignee=ben.source,
                                        labels=["Bug", "API"], status="paused"), None)
    assert (issue.assignee, issue.assignee_name, issue.labels, issue.status) == (ben.source, "Ben", ["Bug", "API"], "paused")
    assert issue.participants == [{"source": ben.source, "name": "Ben"}]
    assert (issue.id, ben.source, owner.source) in signals.signals
    for author in (owner, ben):
        change = IssueChange(frozenset({"assignee"}), assignee="openagents:agent-alpha")
        with pytest.raises(IssueRejected, match="Issue assignees must be human workspace members") as refusal:
            operations.update_issue(issue.id, author, IssueViewer(), change, None)
        assert refusal.value.reason == "invalid"
    issue.assignee = "openagents:agent-alpha"
    operations.update_issue(issue.id, ben, IssueViewer("ben@test"),
                            IssueChange(frozenset({"assignee"}), assignee=owner.source), None)
    assert issue.assignee == owner.source
    with pytest.raises(IssueRejected, match="You do not have permission to reassign this issue"):
        operations.update_issue(issue.id, ben, IssueViewer("ben@test"), IssueChange(frozenset({"assignee"})), None)
    assert issue.assignee == owner.source and work.committed == 2


def test_issue_create_assigns_a_person_and_deduplicates_attachments_without_starting_work(ports):
    work, issues, _, signals, attachments, rooms, *_ = ports
    operations = IssueOperations(*ports)
    author = IssueAuthor("human:author@test", "Author")
    issues.members["ben@test"] = SimpleNamespace(email="BEN@test", display_name="Ben")
    attachments.entries["guide"] = IssueKnowledgeFact("guide", True, True)
    attachments.records["file"] = IssueFileFact(File("file", "private"), True, True)
    attachments.shareable.add("file")
    reader = issue_reader("human", "author@test")
    issue = operations.open_issue(author, IssueDraft("Evidence", "Ask @ben@test first", assignee="human:ben@test",
                                                     knowledge_ids=("guide", "guide"), file_ids=("file",)), reader)
    assert (issue.assignee, issue.assignee_name, issue.participants) == (
        "human:ben@test", "Ben", [{"source": "human:ben@test", "name": "Ben"}],
    )
    assert issue.knowledge_ids == ["guide"] and issue.file_ids == ["file"] and attachments.promoted == ["file"]
    assert rooms.by_name == {} and issues.room_links[issue.id] == [] and work.committed == 1
    assert signals.signals == [(issue.id, author.source), (issue.id, issue.assignee, author.source)]
    issues.agents["agent-alpha"] = SimpleNamespace(
        agent_name="agent-alpha", owner_email="author@test", status="active",
    )
    for assignee, message in (("openagents:agent-alpha", "Issue assignees must be human workspace members"),
                              ("human:outside@test", "Choose a workspace member")):
        with pytest.raises(IssueRejected, match=message):
            operations.open_issue(author, IssueDraft("Refused", assignee=assignee), reader)
    assert list(issues.issues) == [issue.id]


def test_editing_files_does_not_recheck_unchanged_knowledge(ports):
    _, issues, _, _, attachments, *_ = ports
    row = issues.issues["card"] = Card("card", 1, None, knowledge_ids=["private"], file_ids=["previous"])
    author = IssueAuthor("human:other@test", "Other")
    IssueOperations(*ports).update_issue(row.id, author, IssueViewer("other@test"),
                                        IssueChange(frozenset({"file_ids"}), file_ids=[]),
                                        issue_reader("human", "other@test"))
    assert (row.knowledge_ids, row.file_ids, attachments.checked) == (["private"], [], [])


def test_creator_sets_changes_and_clears_calendar_due_date_with_author_history(ports):
    _, issues, *_ = ports
    operations = IssueOperations(*ports)
    row = issues.issues["card"] = Card("card", 1, None, status="closed")
    author = IssueAuthor("human:author@test", "Author")
    for value in (date(2028, 2, 29), date(2028, 3, 1), None, None):
        edit = IssueChange(frozenset({"due_date"}), due_date=value)
        assert operations.update_issue(row.id, author, IssueViewer("author@test"), edit, None).due_date == value
    operations.update_issue(row.id, author, IssueViewer("author@test"),
                            IssueChange(frozenset({"title"}), title="Renamed"), None)
    assert [entry[1:] for entry in issues.records] == [
        (author.source, "2028-02-29", "due_date"), (author.source, "2028-03-01", "due_date"),
        (author.source, "", "due_date"),
    ]


def test_only_creator_or_admin_can_change_due_date_even_when_assigned_or_spoofed(ports):
    work, issues, *_ = ports
    operations = IssueOperations(*ports)
    author = IssueAuthor("human:author@test", "Author")
    assignee = IssueAuthor("human:ben@test", "Ben")
    existing = date(2026, 12, 31)
    row = issues.issues["card"] = Card("card", 1, None, assignee=assignee.source, due_date=existing)
    for actor, identity in ((assignee, IssueViewer("ben@test")), (author, IssueViewer())):
        for value in (None, date(2027, 1, 1)):
            edit = IssueChange(frozenset({"due_date", "title"}), due_date=value, title="Must not save")
            with pytest.raises(IssueRejected, match="Only the person who opened this issue or a workspace admin"):
                operations.update_issue(row.id, actor, identity, edit, None)
    assert (row.due_date, row.title, issues.records, work.committed) == (existing, "Example", [], 0)

    bot = IssueAuthor("openagents:agent-alpha", "Agent Alpha")
    row = issues.issues["bot-card"] = Card("bot-card", 2, None, created_by=bot.source)
    edit = IssueChange(frozenset({"due_date"}), due_date=date(2028, 2, 29))
    for actor, viewer in ((bot, IssueViewer()), (author, IssueViewer("ben@test"))):
        with pytest.raises(IssueRejected, match="Only the person who opened this issue or a workspace admin"):
            operations.update_issue(row.id, actor, viewer, edit, None)
    assert (row.due_date, issues.records, work.committed) == (None, [], 0)


def test_issue_label_suggestions_keep_the_first_spelling_and_sort(ports):
    _, issues, *_ = ports
    issues.issues["one"] = Card("one", 1, None, labels=["Bug", "暂停"])
    issues.issues["two"] = Card("two", 2, None, labels=["bug", "API"])
    assert IssueOperations(*ports).list_labels() == ["API", "Bug", "暂停"]


def test_bot_issue_create_explains_an_unknown_assignee_without_writing(ports):
    work, issues, _, signals, *_ = ports
    operations = IssueOperations(*ports)
    wanted = "absent@issue.test"

    with pytest.raises(IssueRejected) as refused:
        operations.bot_open_issue("agent-alpha", "human:author@test", BotIssueDraft("Refused", "", "", wanted, False, ""))

    assert str(refused.value) == (
        f'"{wanted}" is not a person of this team. Use "asker", a team member\'s id (workspace_list_people) or email, or leave assignee out.'
    )
    assert not (issues.issues or issues.records or signals.signals or work.committed)


@pytest.mark.parametrize(("number", "change", "reason", "message"), [
    pytest.param(99, {"status": "closed"}, "missing",
                 "There is no issue #99. List the issues to find its number.", id="unknown-number"),
    pytest.param(1, {"status": "gone"}, "invalid",
                 "status is one of open, in_progress, paused, verifying, closed.", id="unknown-status"),
    pytest.param(1, {"board": "\u0e44\u0e21\u0e48\u0e21\u0e35"}, "missing",
                 'No board is named "\u0e44\u0e21\u0e48\u0e21\u0e35". List the boards, or call again with create_board true.',
                 id="unknown-board"),
    pytest.param(1, {"assignee": "absent@issue.test"}, "invalid",
                 '"absent@issue.test" is not a person of this team. Use "asker", a team member\'s id (workspace_list_people) or email, or "none".',
                 id="unknown-assignee"),
])
def test_bot_issue_update_refuses_invalid_changes_without_writing(ports, number, change, reason, message):
    work, issues, boards, signals, *_ = ports
    operations = IssueOperations(*ports)
    asker = "human:author@test"
    issue = issues.issues["card"] = Card("card", 1, None, created_by=asker)
    before = vars(issue).copy()
    draft = BotIssueChange(**{"title": "", "description": "", "status": "", "board": "",
                              "assignee": "", "create_board": False, **change})

    with pytest.raises(IssueRejected) as refused:
        operations.bot_update_issue("agent-alpha", asker, number, draft)

    assert (refused.value.reason, str(refused.value)) == (reason, message)
    assert (list(issues.issues), vars(issue)) == ([issue.id], before)
    assert not (boards.boards or issues.records or signals.signals or work.committed or work.written)


def test_bot_assigns_to_the_asker_when_the_asker_opened_the_issue(ports):
    work, issues, _, signals, *_ = ports
    asker = "human:author@test"
    issues.members["author@test"] = SimpleNamespace(email="author@test", display_name="Author")
    card = issues.issues["card"] = Card("card", 1, None, created_by=asker)
    operations = IssueOperations(*ports)
    result = operations.bot_update_issue("agent-alpha", asker, 1, BotIssueChange("", "", "", "", "asker", False))
    assert result.changes == ("given to Author",)
    assert (card.assignee, card.assignee_name) == (asker, "Author")
    assert issues.records == [(card.id, "openagents:agent-alpha", "assigned this issue to Author", "activity")]
    assert work.committed == 1 and len(signals.signals) == 1


@pytest.mark.parametrize("holds_issue", [False, True], ids=["stranger", "current-assignee"])
def test_bot_refuses_a_stranger_but_the_current_askers_noop_writes_nothing(ports, holds_issue):
    work, issues, _, signals, *_ = ports
    asker = "human:author@test"
    issues.members["author@test"] = SimpleNamespace(email="author@test", display_name="Author")
    existing = asker if holds_issue else "human:current@test"
    card = issues.issues["card"] = Card("card", 1, None, created_by="human:creator@test", assignee=existing)
    original_time = card.updated_at
    operations = IssueOperations(*ports)
    change = BotIssueChange("", "", "", "", "asker", False)
    if holds_issue:
        assert operations.bot_update_issue("agent-alpha", asker, 1, change).changes == ()
    else:
        with pytest.raises(IssueRejected) as refused:
            operations.bot_update_issue("agent-alpha", asker, 1, change)
        assert str(refused.value) == "Only whoever opened #1 or has it now may give it to someone else."
    assert (card.assignee, card.updated_at) == (existing, original_time)
    assert (issues.saved, issues.records, signals.signals, work.committed) == ([], [], [], 0)
