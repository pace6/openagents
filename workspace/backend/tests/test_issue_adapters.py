from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.business.issue_discussion import IssueCopyCollision, ParticipantFact
from app.business.issues import IssueAttachmentReader, IssueAuthor, IssueDraft, IssueFilter, IssueLaneQuery, IssueListQuery
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileAccess, PostgresFileRecords
from app.infrastructure.postgres.issue_discussion import (
    PostgresIssueDiscussionAccess, PostgresIssueDiscussionStore, PostgresIssueDiscussionWork,
)
from app.infrastructure.postgres.issues import PostgresIssueAttachments, PostgresIssueBoards, PostgresIssueSignals, PostgresIssues
from app.models import (
    Channel, ChannelMember, EventRecord, FileRecord, Issue, IssueAgentSharing, IssueBoard, IssueComment, IssueThread,
    KanbanTask, KnowledgeEntry, NotificationRecord, User, Workspace, WorkspaceMember, WorkspaceMembership,
)


@pytest.fixture
def records(db):
    first, second = Workspace(name="Issues"), Workspace(name="Other")
    db.add_all((first, second))
    db.flush()
    board = IssueBoard(id="shipping", name="Shipping", workspace_id=first.id, created_by="human:owner@example.test")
    db.add(board)
    db.flush()
    updated = datetime(2026, 12, 8, tzinfo=timezone.utc)

    def card(key, number, *, workspace=first, **values):
        issue = Issue(id=key, number=number, workspace_id=workspace.id, created_by="human:owner@example.test",
                      updated_at=updated + timedelta(seconds=number), **values)
        db.add(issue)
        db.flush()
        return issue

    def channel(key, *, workspace=first, **values):
        row = Channel(name=key, workspace_id=workspace.id, **values)
        db.add(row)
        db.flush()
        return row

    def person(email, workspace=first, *, name=None):
        row = User(email=email, display_name=name)
        db.add(row)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=workspace.id, user_id=row.id, role="member"))
        db.flush()
        return row

    def file(key, *, workspace=first, **values):
        row = FileRecord(id=key, workspace_id=workspace.id, filename=f"{key}.txt", size=1, content_type="text/plain",
                         storage_key=key, uploaded_by="human:owner@example.test", owner="human:owner@example.test", **values)
        db.add(row)
        db.flush()
        return row

    def knowledge(key, *, workspace=first, **values):
        row = KnowledgeEntry(id=key, workspace_id=workspace.id, slug=key, title=key, created_by="human:owner@example.test",
                             owner="human:owner@example.test", **values)
        db.add(row)
        db.flush()
        return row

    return SimpleNamespace(db=db, workspace=first, other=second, board=board, card=card,
                           channel=channel, person=person, file=file, knowledge=knowledge)


def test_find_filters_the_workspace_before_selecting_the_page(records):
    """Issues.find filters by board, assignee, status and literal search before pagination."""
    a = records.card("team-open", 1, title="100%_ready", assignee="human:reader@example.test")
    b = records.card("ship-verifying", 2, title="Package", description="100%_Ready", status="verifying",
                     assignee="human:READER@example.test", board_id=records.board.id)
    c = records.card("team-unassigned", 3, title="100Xready", assignee="")
    records.card("team-null-assignee", 4, title="Unassigned")
    records.card("team-paused", 5, title="100%_ready", status="paused", assignee="human:reader@example.test")
    records.card("team-closed", 6, title="100%_ready", status="closed", assignee="human:reader@example.test")
    bot = records.card("team-bot", 7, title="Bot", assignee="openagents:scout")
    progress = records.card("team-progress", 8, title="100%_ready", status="in_progress", assignee="human:reader@example.test")
    records.card("peer", 9, title="100%_ready", assignee="human:peer@example.test")
    records.card("another-workspace", 1, workspace=records.other, title="100%_ready",
                 assignee="human:reader@example.test")
    with open_read_scope(records.db, records.workspace.id):
        issues = PostgresIssues()
        filters = IssueFilter(active=True, assignees=("human:reader@example.test",), text="%_ready")
        first = issues.find(IssueListQuery(filters, 0, 1), None)
        second = issues.find(IssueListQuery(filters, first.next_offset, 1), None)
        third = issues.find(IssueListQuery(filters, second.next_offset, 1), None)
        assert (first.issues, first.next_offset, second.issues, second.next_offset) == ([progress], 1, [b], 2)
        assert (third.issues, third.next_offset) == ([a], None)
        team = issues.find(IssueListQuery(IssueFilter("team", status="open", text="ready"), 0, 10), None)
        shipping = issues.find(IssueListQuery(IssueFilter("shipping"), 0, 10), records.board.id)
        unassigned = issues.find(IssueListQuery(IssueFilter(unassigned=True, active=True), 0, 10), None)
        assert [card.id for card in team.issues] == ["peer", c.id, a.id] and shipping.issues == [b]
        assert [item.id for item in unassigned.issues] == ["team-null-assignee", c.id]
        assert issues.find(IssueListQuery(IssueFilter(assignees=("openagents:scout",)), 0, 10), None).issues == [bot]
        assert issues.find(IssueListQuery(IssueFilter(assignees=("human:nobody@test",)), 0, 10), None).issues == []
        closed = issues.find(IssueListQuery(IssueFilter(status="closed", text="100%"), 0, 10), None)
        assert [item.id for item in closed.issues] == ["team-closed"]
        assert [item.id for item in issues.find(IssueListQuery(IssueFilter(status="paused"), 0, 10), None).issues] == ["team-paused"]
        assert issues.find(IssueListQuery(IssueFilter(status="verifying"), 0, 10), None).issues == [b]
        assert issues.find(IssueListQuery(IssueFilter(text="not here"), 0, 10), None).issues == []
        flat = issues.find(IssueListQuery(IssueFilter(), 0, 20), None)
        assert {row.id for row in flat.issues} == {
            "team-open", "ship-verifying", "team-unassigned", "team-null-assignee",
            "team-paused", "team-closed", "team-bot", "team-progress", "peer",
        }
        assert flat.next_offset is None
        a.kanban_position = 5
        c.kanban_position = 1
        records.db.flush()
        lane = IssueFilter(board="team", status="open")
        one = issues.find(IssueLaneQuery(lane, 0, 1), None)
        two = issues.find(IssueLaneQuery(lane, one.next_offset, 1), None)
        assert [row.id for row in one.issues] == ["peer"]
        assert (one.next_offset, one.next_in_column) == (1, {"open": "team-bot"})
        assert [row.id for row in two.issues] == ["team-bot"]
        assert (two.next_offset, two.next_in_column) == (2, {"open": "team-null-assignee"})
        tail = issues.find(IssueLaneQuery(lane, 3, 3), None)
        assert (tail.issues, tail.next_offset, tail.next_in_column) == ([c, a], None, {})

        split = IssueBoard(id="lanes", name="Lanes", workspace_id=records.workspace.id,
                           created_by="human:owner@example.test")
        records.db.add(split)
        records.db.flush()
        records.db.add_all(
            Issue(id=f"lane-{n}", workspace_id=records.workspace.id, board_id=split.id, number=n,
                  title=str(n), created_by="human:owner@example.test",
                  status="open" if n <= 150 else "closed", kanban_position=1 if n == 105 else None)
            for n in range(101, 351)
        )
        records.db.flush()
        first = issues.find(IssueLaneQuery(IssueFilter(board="lanes"), 0, 100), split.id)
        second = issues.find(IssueLaneQuery(IssueFilter(board="lanes"), first.next_offset, 100), split.id)
        opened = [row.id for row in first.issues if row.status == "open"]
        assert len(opened) == 50 and (opened[0], opened[-1]) == ("lane-150", "lane-105")
        assert (first.next_offset, first.next_in_column) == (100, {"closed": "lane-250"})
        assert second.next_offset is None and second.issues[0].id == "lane-250"
        assert len({row.id for row in first.issues + second.issues}) == 250


def test_issue_count_applies_all_filters_before_paging(records):
    """Issues.count counts matching cards across the whole result."""
    filters = IssueFilter("shipping", active=True, assignees=("human:reader@example.test",), text="%_ready")
    for index, (workspace, board, status, assignee, title) in enumerate((
        (records.workspace, records.board.id, "open", "human:reader@example.test", "100%_ready"),
        (records.workspace, records.board.id, "in_progress", "human:READER@example.test", "100%_ready"),
        (records.workspace, records.board.id, "paused", "human:reader@example.test", "100%_ready"),
        (records.workspace, records.board.id, "open", "human:other@example.test", "100%_ready"),
        (records.workspace, records.board.id, "open", "human:reader@example.test", "100XYready"),
        (records.workspace, None, "open", "human:reader@example.test", "100%_ready"),
        (records.other, None, "open", "human:reader@example.test", "100%_ready"),
    ), 1):
        records.card(f"count-{index}", index, workspace=workspace, board_id=board, status=status, assignee=assignee, title=title)
    with open_read_scope(records.db, records.workspace.id):
        assert PostgresIssues().count(filters, records.board.id) == 2
        assert PostgresIssues().count(IssueFilter(), None) == 6


def test_issue_create_enforces_workspace_number_and_allows_equal_titles(records):
    """Issues.create flushes the new issue under the Workspace's unique number constraint."""
    author = IssueAuthor("human:owner@example.test", "Owner")
    draft = IssueDraft("Same title", assignee="human:ben@example.test")
    with open_read_scope(records.db, records.workspace.id):
        adapter = PostgresIssues()
        first = adapter.create(1, author, draft, "Ben", [])
        second = adapter.create(2, author, draft, None, [])
        assert first.id != second.id
        with pytest.raises(IntegrityError), records.db.begin_nested():
            adapter.create(1, author, draft, None, [])
    with open_read_scope(records.db, records.other.id):
        foreign = PostgresIssues().create(1, author, draft, None, [])
    assert foreign.workspace_id == records.other.id and foreign.id != first.id
    records.db.commit()
    with Session(records.db.get_bind()) as reader:
        assert (reader.get(Issue, first.id).assignee, reader.get(Issue, first.id).assignee_name) == (
            "human:ben@example.test", "Ben",
        )


def test_issue_save_commits_leap_day_date_changes_and_rank_reset(records):
    """Issues.save persists a changed date and board rank on the supplied record."""
    issue = records.card("calendar", 1, title="Calendar", board_id=records.board.id, kanban_position=15)
    key = issue.id
    records.db.commit()
    for due in (date(2028, 2, 29), date(2028, 3, 1), None):
        with open_read_scope(records.db, records.workspace.id):
            issue.due_date = due
            issue.board_id = None
            issue.kanban_position = None
            PostgresIssues().save(issue)
            records.db.commit()
        with Session(records.db.get_bind()) as reader:
            saved_issue = reader.get(Issue, key)
            assert (saved_issue.due_date, saved_issue.board_id, saved_issue.kanban_position) == (due, None, None)


def test_issue_history_write_preserves_the_text_and_verified_author(records):
    """Issues.append_comment persists the supplied text and author for each history kind."""
    issue = records.card("calendar", 1, title="Calendar")
    author = IssueAuthor("human:ann@example.test", "Ann")
    entries = [
        ("due_date", "2028-02-29"), ("due_date", "2028-03-01"), ("due_date", ""),
        ("activity", "moved this issue to Shipping"), ("activity", "moved this issue to Team issues"),
        ("status", "verifying → closed"), ("status", "closed → open"),
    ]
    with open_read_scope(records.db, records.workspace.id):
        for kind, text in entries:
            PostgresIssues().append_comment(issue, author, text, kind)
        records.db.commit()
    with Session(records.db.get_bind()) as reader:
        rows = list(reader.scalars(select(IssueComment).where(IssueComment.issue_id == issue.id)))
        assert sorted((row.kind, row.content, row.author, row.author_name) for row in rows) == sorted(
            (kind, text, author.source, author.name) for kind, text in entries
        )


def test_active_counts_exclude_paused_and_closed_cards(records):
    """Issues.active_counts groups open, in-progress and verifying issues by board."""
    for number, status in enumerate(("open", "in_progress", "verifying", "paused", "closed"), 1):
        records.card(f"team-{status}", number, title=status, status=status)
        records.card(f"board-{status}", number + 5, title=status, status=status, board_id=records.board.id)
    records.card("another-workspace", 1, workspace=records.other, title="Open there")
    with open_read_scope(records.db, records.workspace.id):
        assert PostgresIssues().active_counts() == {None: 3, records.board.id: 3}


def test_board_version_counts_only_cards_on_that_board(records):
    """Issues.board_version returns the card count and newest write for the requested board."""
    records.card("team-old", 1, title="Older")
    team_latest = records.card("team-new", 2, title="Newer")
    shipping = records.card("custom", 3, title="Shipping", board_id=records.board.id)
    records.card("foreign", 5, workspace=records.other, title="Other workspace")
    with open_read_scope(records.db, records.workspace.id):
        issues = PostgresIssues()
        assert issues.board_version(None) == (2, team_latest.updated_at)
        assert issues.board_version(records.board.id) == (1, shipping.updated_at)


def test_labels_select_only_the_workspaces_stored_label_lists(records):
    """Issues.labels reads label lists unchanged and excludes other workspaces."""
    records.card("one", 1, title="One", labels=["new", "Fix"])
    records.card("two", 2, title="Two", labels=["fix", "Discuss"])
    records.card("other", 1, workspace=records.other, title="Other", labels=["secret"])
    with open_read_scope(records.db, records.workspace.id):
        assert sorted(map(tuple, PostgresIssues().labels())) == [("fix", "Discuss"), ("new", "Fix")]


def test_list_details_returns_nonstatus_counts_and_current_room_links(records):
    """Issues.list_details counts comments by issue and omits links to deleted rooms."""
    first = records.card("first", 1, title="One")
    second = records.card("second", 2, title="Two")
    records.db.add_all([
        IssueComment(issue_id=first.id, author="human:reader@example.test", kind=kind, content=kind)
        for kind in ("comment", "activity", "status", "result")
    ])
    visible = Channel(workspace_id=records.workspace.id, name="shipping-room", status="active")
    deleted = Channel(workspace_id=records.workspace.id, name="deleted-room", status="deleted")
    records.db.add_all((visible, deleted))
    records.db.flush()
    records.db.add_all([IssueThread(issue_id=first.id, channel_id=channel.id) for channel in (visible, deleted)])
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        counts, links = PostgresIssues().list_details([first.id, second.id])
    assert counts == {first.id: 3}
    assert links == [(first.id, visible.name)]


def test_board_name_lookup_is_case_insensitive_and_scoped(records):
    """Boards.name_in_use matches case-insensitively and excludes the renamed board."""
    boards = PostgresIssueBoards()
    with open_read_scope(records.db, records.workspace.id):
        assert boards.name_in_use("sHiPpInG")
        assert not boards.name_in_use("sHiPpInG", exclude=records.board.id)
    with open_read_scope(records.db, records.other.id):
        assert not boards.name_in_use("sHiPpInG")


def test_boards_list_is_scoped_and_orders_ties_by_id(records):
    """Boards.list orders creation times and then board IDs within the Workspace."""
    at = datetime(2026, 12, 8, tzinfo=timezone.utc)
    records.board.created_at = at
    for key, workspace, time in (
        ("early", records.workspace, at - timedelta(days=1)), ("a", records.workspace, at),
        ("z", records.workspace, at), ("foreign", records.other, at - timedelta(days=1)),
    ):
        records.db.add(IssueBoard(id=key, name=key, workspace_id=workspace.id, created_at=time,
                                  created_by="human:owner@example.test"))
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        assert [row.id for row in PostgresIssueBoards().list()] == ["early", "a", "shipping", "z"]


def test_board_rename_is_committed_to_the_loaded_row(records):
    """Boards.rename updates the loaded board and leaves another Workspace's board alone."""
    original = records.board
    foreign = IssueBoard(id="foreign", workspace_id=records.other.id, name="Shipping", created_by=original.created_by)
    records.db.add(foreign)
    with open_read_scope(records.db, records.workspace.id):
        PostgresIssueBoards().rename(original, "Archive")
        records.db.commit()
    with Session(records.db.get_bind()) as reader:
        assert reader.get(IssueBoard, original.id).name == "Archive"
        assert reader.get(IssueBoard, foreign.id).name == "Shipping"


def test_issue_linked_rooms_exclude_deleted_and_foreign_rooms_in_link_order(records):
    """Issues.linked_rooms uses link creation order within the issue's Workspace."""
    issue = records.card("card", 1, title="Open")
    other_issue = records.card("other", 2, title="Other")
    at = datetime(2026, 12, 8, tzinfo=timezone.utc)
    for key, workspace, status, offset, card in (
        ("a-late", records.workspace, "active", 2, issue),
        ("z-first", records.workspace, "active", 1, issue),
        ("archived", records.workspace, "archived", 3, issue),
        ("deleted", records.workspace, "deleted", 0, issue),
        ("foreign", records.other, "active", -1, issue),
        ("other-link", records.workspace, "active", 0, other_issue),
    ):
        channel = records.channel(key, workspace=workspace, status=status)
        records.db.add(IssueThread(issue_id=card.id, channel_id=channel.id, created_at=at + timedelta(seconds=offset)))
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        rooms = PostgresIssues().linked_rooms(issue)
        assert [(room.name, room.status) for room in rooms] == [
            ("z-first", "active"), ("a-late", "active"), ("archived", "archived"),
        ]


def test_issue_public_room_fact_distinguishes_private_linked_work(records):
    """IssueDiscussionAccess.public_room reports private linked work as private."""
    public = records.channel("public-work", visibility="public")
    private = records.channel("private-work", visibility="private")
    with open_read_scope(records.db, records.workspace.id):
        access = PostgresIssueDiscussionAccess(None)
        assert access.public_room(public) is True and access.public_room(private) is False


def test_issue_lane_ranks_use_scope_rank_and_id(records):
    """Issues.lane_ranks excludes the moving card and other Workspaces, boards and lanes."""
    moving = records.card("moving", 1, title="Moving", status="verifying", kanban_position=1)
    for key, number, attrs in (
        ("b", 2, {"kanban_position": 10}), ("a", 3, {"kanban_position": 10}), ("fallback", 4, {}),
        ("other-lane", 5, {"status": "open"}), ("other-board", 6, {"board_id": records.board.id}),
        ("other-space", 5, {"workspace": records.other}),
    ):
        records.card(key, number, title=key, **({"status": "verifying"} | attrs))
    with open_read_scope(records.db, records.workspace.id):
        assert PostgresIssues().lane_ranks(moving, "verifying") == [("fallback", -4096), ("a", 10), ("b", 10)]


def test_issue_participant_uses_case_insensitive_email_and_membership(records):
    """Issues.participant resolves a case-insensitive email only in the Workspace."""
    member = records.person("Owner@Example.test", name="Owner")
    records.person("foreign@example.test", records.other, name="Foreign")
    with open_read_scope(records.db, records.workspace.id):
        assert PostgresIssues().participant("OWNER@example.TEST") == member
        assert PostgresIssues().participant("foreign@example.test") is None


def test_issue_room_sharing_requires_a_link_from_a_different_issue(records):
    """Issues.room_is_shared matches the room ID and excludes the requesting issue's own link."""
    first = records.card("first", 1, title="First")
    second = records.card("second", 2, title="Second")
    room = records.channel("00000000-0000-0000-0000-000000000001")
    unrelated = records.channel("other-room")
    records.db.add_all([IssueThread(issue_id=first.id, channel_id=room.id),
                        IssueThread(issue_id=second.id, channel_id=unrelated.id)])
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        assert PostgresIssues().room_is_shared(first, room) is False
        records.db.add(IssueThread(issue_id=second.id, channel_id=room.id))
        records.db.flush()
        different_snapshot = SimpleNamespace(id=room.id, name="renamed-in-a-later-snapshot")
        assert PostgresIssues().room_is_shared(first, different_snapshot) is True


def test_stored_comments_exclude_status_and_keep_newest_first(records):
    """Issues.stored_comments pages comments and results without activity or status history."""
    issue = records.card("one", 1, title="One")
    other = records.card("two", 2, title="Two")
    timestamp = datetime(2026, 12, 8, tzinfo=timezone.utc)
    entries = [("bot-note", "comment", issue), ("result", "result", issue),
               ("status", "status", issue), ("activity", "activity", issue), ("foreign", "comment", other)]
    records.db.add_all([IssueComment(id=key, issue_id=card.id, author="openagents:nok", kind=kind,
                                     content=key, created_at=timestamp) for key, kind, card in entries])
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        issues = PostgresIssues()
        first = issues.stored_comments(issue, 0, 1)
        second = issues.stored_comments(issue, 1, 10)
    assert [(entry.id, entry.content, entry.author) for entry in first + second] == [
        ("result", "result", "openagents:nok"), ("bot-note", "bot-note", "openagents:nok"),
    ]


def test_append_keeps_comment_attribution_and_attachment_ids(records):
    """IssueDiscussionStore.append persists attribution and attachment ids."""
    issue = records.card("card", 1, title="Review stock")
    with open_read_scope(records.db, records.workspace.id):
        store = PostgresIssueDiscussionStore()
        author = IssueAuthor("human:bob-id", "Bob")
        with pytest.raises(IntegrityError), records.db.begin_nested():
            store.append(issue, author, "A plain comment", [], "")
            records.db.flush()
        store.append(issue, author, "", ["shot"], None)
        records.db.commit()
    (comment,) = records.db.scalars(select(IssueComment)).all()
    assert (comment.author, comment.author_name, comment.content, comment.kind, comment.file_ids) == (
        "human:bob-id", "Bob", "", "comment", ["shot"],
    )
    assert comment.created_at is not None


def test_discussion_comment_receipt_keeps_literal_utc_offset(records):
    """IssueDiscussionStore.comment_receipt encodes the stored time with +00:00."""
    issue = records.card("card", 1, title="Review")
    note = IssueComment(id="note", issue_id=issue.id, author="human:writer@example.test", author_name="Writer",
                        kind="comment", content="", file_ids=["shot"], created_at=datetime(2026, 12, 8, 8, 30))
    records.db.add(note)
    records.db.flush()
    records.db.refresh(note)
    receipt = PostgresIssueDiscussionStore().comment_receipt(note)
    assert receipt == {
        "id": "note", "author": "human:writer@example.test", "author_name": "Writer",
        "content": "", "kind": "comment", "source_event_id": None, "file_ids": ["shot"],
        "created_at": "2026-12-08T08:30:00+00:00",
    }


def test_discussion_omits_chat_rooms_and_projects_each_work_reply_once(records):
    """IssueDiscussionStore.discussion merges work replies with saved results and comments."""
    issue = records.card("card", 1, title="Review stock")
    work = Channel(workspace_id=records.workspace.id, name="work", status="active")
    chat = Channel(workspace_id=records.workspace.id, name="chat", status="active", is_channel=True)
    records.db.add_all([work, chat])
    at = datetime(2026, 2, 10, tzinfo=timezone.utc)
    for key, room, kind in (("a-reply", work, "chat"), ("thinking", work, "thinking"),
                            ("off-topic", chat, "chat"), ("unlinked", None, "chat")):
        records.db.add(EventRecord(id=key, network_id=records.workspace.id, source="openagents:agent-alpha",
                                   type="workspace.message.posted", target=f"channel/{room.name if room else 'other'}",
                                   timestamp=int(at.timestamp() * 1000), payload={"content": key, "message_type": kind}))
    records.db.add(IssueComment(id="b-note", issue_id=issue.id, author="human:owner@example.test", kind="comment",
                                content="@agent-alpha Investigate the cause", created_at=at))
    records.db.flush()
    store = PostgresIssueDiscussionStore()
    with open_read_scope(records.db, records.workspace.id):
        assert [row["id"] for row in store.discussion(issue, [work, chat])] == ["a-reply", "b-note"]
        assert [row["id"] for row in store.discussion(issue, [work, chat], limit=20)] == ["a-reply", "b-note"]
        records.db.add(IssueComment(id="c-result", issue_id=issue.id, author="openagents:agent-alpha",
                                    kind="result", source_event_id="a-reply", content="a-reply", created_at=at))
        records.db.flush()
        result = store.discussion(issue, [work, chat])
        bounded = store.discussion(issue, [work, chat], limit=20)
    assert [row["id"] for row in result] == ["b-note", "c-result"]
    assert bounded == result
    assert bounded[0]["content"] == "@agent-alpha Investigate the cause"
    assert (result[-1]["author"], result[-1]["content"], result[-1]["reply_channel_name"]) == (
        "openagents:agent-alpha", "a-reply", "work",
    )


def test_latest_work_reply_ignores_agent_thinking(records):
    """IssueDiscussionStore.latest selects the most recent agent chat in each supplied room."""
    work = Channel(workspace_id=records.workspace.id, name="work")
    for timestamp, key, room, author, kind in (
        (1, "chat", "work", "openagents:agent-alpha", "chat"),
        (2, "thinking", "work", "openagents:agent-alpha", "thinking"),
        (3, "human", "work", "human:owner@example.test", "chat"),
        (4, "other", "other", "openagents:agent-alpha", "chat"),
    ):
        records.db.add(EventRecord(id=key, network_id=records.workspace.id, source=author, target=f"channel/{room}",
                                   type="workspace.message.posted", timestamp=timestamp,
                                   payload={"content": key, "message_type": kind}))
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        assert PostgresIssueDiscussionStore().latest([work]) == {
            "work": {"author": "openagents:agent-alpha", "id": "chat", "content": "chat"},
        }


def test_discussion_room_lookup_excludes_deleted_and_foreign_rooms(records):
    """IssueDiscussionStore.room resolves only a live room in the current Workspace."""
    local = records.channel("local", status="active")
    records.channel("deleted", status="deleted")
    records.channel("foreign", workspace=records.other, status="active")
    with open_read_scope(records.db, records.workspace.id):
        store = PostgresIssueDiscussionStore()
        assert store.room("local") is local
        assert store.room("deleted") is None
        assert store.room("foreign") is None


def test_discussion_copied_selects_the_receipt_by_issue_and_event(records):
    """IssueDiscussionStore.copied keys a receipt by both issue and event ID."""
    one = records.card("one", 1, title="One")
    two = records.card("two", 2, title="Two")
    for key in ("post-x", "post-y"):
        records.db.add(EventRecord(id=key, network_id=records.workspace.id, target="channel/work",
                                   source="openagents:alpha", type="workspace.message.posted", timestamp=100))
    records.db.flush()
    for issue, event, note in ((one, "post-x", "copy-1x"), (two, "post-x", "copy-2x"), (one, "post-y", "copy-1y")):
        records.db.add(IssueComment(id=note, issue_id=issue.id, source_event_id=event, kind="result",
                                    author="openagents:alpha", content=note))
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        store = PostgresIssueDiscussionStore()
        assert store.copied(one.id, "post-x")["id"] == "copy-1x"
        assert store.copied(two.id, "post-x")["id"] == "copy-2x"
        assert store.copied(one.id, "post-y")["id"] == "copy-1y"
        assert store.copied(two.id, "post-y") is None


def test_discussion_commit_copy_translates_a_real_unique_collision(records):
    """IssueDiscussionWork.commit_copy translates the duplicate issue/source collision on commit."""
    issue = records.card("card", 1, title="Inspect")
    key = issue.id
    records.db.add(EventRecord(id="reply", network_id=records.workspace.id, source="openagents:alpha",
                               target="channel/work", type="workspace.message.posted", timestamp=100))
    records.db.flush()
    records.db.add(IssueComment(id="winner", issue_id=key, source_event_id="reply", author="openagents:alpha",
                                content="Winner", kind="result"))
    records.db.commit()
    with open_read_scope(records.db, records.workspace.id):
        work = PostgresIssueDiscussionWork(None)
        work.open()
        work.write()
        records.db.add(IssueComment(id="duplicate", issue_id=key, source_event_id="reply",
                                    author="openagents:alpha", content="Duplicate", kind="result"))
        with pytest.raises(IssueCopyCollision):
            work.commit_copy()
        records.db.rollback()
    assert records.db.scalars(select(IssueComment.id).where(IssueComment.issue_id == key)).all() == ["winner"]


def test_discussion_save_sharing_keeps_one_setting_per_owner(records):
    """IssueDiscussionStore.save_sharing inserts and replaces one issue owner's preference."""
    issue = records.card("card", 1, title="Review")
    other_issue = records.card("other-card", 2, title="Other")
    with open_read_scope(records.db, records.workspace.id):
        store = PostgresIssueDiscussionStore()
        store.save_sharing(other_issue, "a@example.test", "approval")
        records.db.flush()
        store.save_sharing(issue, "a@example.test", "yes")
        store.save_sharing(issue, "b@example.test", "approval")
        records.db.flush()
        store.save_sharing(issue, "a@example.test", "no")
        records.db.commit()
    assert {(row.issue_id, row.owner_email, row.mode) for row in records.db.scalars(select(IssueAgentSharing))} == {
        (issue.id, "a@example.test", "no"), (issue.id, "b@example.test", "approval"),
        (other_issue.id, "a@example.test", "approval"),
    }


def test_discussion_issued_shares_only_include_active_modes_in_workspace(records):
    """IssueDiscussionStore.issued_shares returns local yes and approval preferences."""
    local = records.card("local", 1, title="Local")
    other = records.card("other", 1, title="Other", workspace=records.other)
    for issue, mode, person in ((local, "yes", "a"), (local, "approval", "b"), (local, "no", "c"), (other, "yes", "d")):
        records.db.add(IssueAgentSharing(issue_id=issue.id, owner_email=f"{person}@example.test", mode=mode))
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        assert {(email, issue.id) for email, issue in PostgresIssueDiscussionStore().issued_shares()} == {
            ("a@example.test", local.id), ("b@example.test", local.id),
        }


def test_discussion_active_agents_excludes_removed_and_foreign_agents(records):
    """IssueDiscussionStore.active_agents includes offline agents and excludes removed or foreign agents."""
    for name, status, workspace in (("ready", "online", records.workspace), ("offline", "offline", records.workspace),
                                    ("removed", "removed", records.workspace), ("foreign", "online", records.other)):
        records.db.add(WorkspaceMember(workspace_id=workspace.id, agent_name=name, status=status))
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        assert {row.agent_name for row in PostgresIssueDiscussionStore().active_agents()} == {"ready", "offline"}


def test_discussion_issue_for_room_scopes_links_and_the_tasks_bridge(records):
    """IssueDiscussionStore.issue_for_room resolves either the Issue link or the Tasks channel join."""
    linked = records.card("linked", 1, title="Linked")
    task_issue = records.card("task-issue", 2, title="Task issue")
    foreign = records.card("foreign", 1, workspace=records.other, title="Foreign")
    work = records.channel("work")
    task_room = records.channel("task-work")
    foreign_room = records.channel("foreign-room", workspace=records.other)
    foreign_task = records.channel("foreign-task")
    foreign_issue = records.channel("foreign-issue")
    records.db.add_all([IssueThread(issue_id=linked.id, channel_id=work.id),
                        IssueThread(issue_id=foreign.id, channel_id=foreign_room.id)])
    for key, workspace, card, room in (
        ("local", records.workspace, task_issue, task_room), ("foreign", records.other, foreign, task_room),
        ("wrong-task-scope", records.other, task_issue, foreign_task),
        ("wrong-issue-scope", records.workspace, foreign, foreign_issue),
    ):
        records.db.add(KanbanTask(id=key, workspace_id=workspace.id, issue_id=card.id, channel_name=room.name,
                                  title=key, created_by=card.created_by))
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        store = PostgresIssueDiscussionStore()
        assert store.issue_for_room(work, task_room=False) is linked
        assert store.issue_for_room(foreign_room, task_room=False) is None
        assert store.issue_for_room(task_room, task_room=True) is task_issue
        assert store.issue_for_room(task_room, task_room=False) is None
        assert store.issue_for_room(foreign_task, task_room=True) is None
        assert store.issue_for_room(foreign_issue, task_room=True) is None
    with open_read_scope(records.db, records.other.id):
        assert PostgresIssueDiscussionStore().issue_for_room(task_room, task_room=True) is foreign


def test_discussion_stage_task_work_link_is_scoped_idempotent_and_parent_owned(records):
    """IssueDiscussionStore.stage_task_work_link stages one Issues link in the caller's Tasks transaction."""
    issue = records.card("local", 1, title="Local")
    other = records.card("foreign", 1, workspace=records.other, title="Foreign")
    room = records.channel("linked-task")
    foreign_room = records.channel("foreign-task", workspace=records.other)
    with open_read_scope(records.db, records.workspace.id):
        store = PostgresIssueDiscussionStore()
        store.stage_task_work_link(issue.id, room.name)
        records.db.flush()
        store.stage_task_work_link(issue.id, room.name)
        store.stage_task_work_link(other.id, room.name)
        store.stage_task_work_link(issue.id, foreign_room.name)
        records.db.flush()
    assert records.db.execute(select(IssueThread.issue_id, IssueThread.channel_id)).all() == [(issue.id, room.id)]
    records.db.rollback()
    assert records.db.scalars(select(IssueThread)).all() == []


def test_discussion_task_context_reads_ten_latest_nonstatus_comments(records):
    """IssueDiscussionStore.task_context returns up to ten recent nonstatus notes for Tasks."""
    issue = records.card("local", 1, title="Local")
    foreign = records.card("foreign", 1, workspace=records.other, title="Foreign")
    sibling = records.card("sibling", 2, title="Local sibling")
    at = datetime(2026, 12, 8, tzinfo=timezone.utc)
    for n in range(13):
        records.db.add(IssueComment(id=f"note-{n}", issue_id=issue.id, author=issue.created_by,
                                    kind="status" if n == 12 else "comment", content=f"Note {n}",
                                    created_at=at + timedelta(seconds=n)))
    records.db.add_all([
        IssueComment(id=card.id, issue_id=card.id, author=issue.created_by, kind="comment",
                     content="Unrelated", created_at=at + timedelta(days=1))
        for card in (sibling, foreign)
    ])
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        store = PostgresIssueDiscussionStore()
        assert store.task_context(foreign.id) == (None, [])
        assert store.task_context(issue.id) == (issue, [(issue.created_by, f"Note {n}") for n in range(11, 1, -1)])


def test_discussion_knowledge_references_keep_active_local_entries_in_input_order(records):
    """IssueDiscussionStore.knowledge_references selects active local Knowledge in input order."""
    records.knowledge("a")
    records.knowledge("z")
    records.knowledge("deleted", status="deleted")
    records.knowledge("foreign", workspace=records.other)
    with open_read_scope(records.db, records.workspace.id):
        found = PostgresIssueDiscussionStore().knowledge_references(["z", "deleted", "foreign", "a", "z"])
    assert [entry.id for entry in found] == ["z", "a", "z"]


def test_discussion_ordered_files_keep_active_local_files_in_input_order(records):
    """IssueDiscussionStore.ordered_files selects active local Files in input order."""
    records.file("a")
    records.file("z")
    records.file("deleted", status="deleted")
    records.file("foreign", workspace=records.other)
    with open_read_scope(records.db, records.workspace.id):
        found = PostgresIssueDiscussionStore().ordered_files(["z", "deleted", "foreign", "a", "z"])
    assert [file.file_id for file in found] == ["z", "a", "z"]


def test_discussion_participant_checks_local_human_and_agent(records):
    """IssueDiscussionAccess.participant looks up humans and agents in the current Workspace."""
    records.person("Owner@example.test", name="Owner")
    records.person("foreign@example.test", records.other)
    records.db.add_all([WorkspaceMember(workspace_id=records.workspace.id, agent_name="local", display_name="Local",
                                        status="offline"),
                        WorkspaceMember(workspace_id=records.other.id, agent_name="foreign", status="online")])
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        access = PostgresIssueDiscussionAccess(PostgresFileAccess())
        assert access.participant("human", "owner@example.test") == ParticipantFact("Owner")
        assert access.participant("human", "foreign@example.test") is None
        assert access.participant("agent", "local") == ParticipantFact("Local", agent_status="offline")
        assert access.participant("agent", "foreign") is None


def test_discussion_file_facts_check_scope_active_state_and_readability(records):
    """IssueDiscussionAccess.file_facts returns active, local file facts with the real Files read decision."""
    records.file("public", visibility="public")
    records.file("private", visibility="private")
    records.file("deleted", visibility="public", status="deleted")
    records.file("foreign", workspace=records.other, visibility="public")
    reader = IssueAttachmentReader("human", "reader@example.test", "member")
    with open_read_scope(records.db, records.workspace.id):
        facts = PostgresIssueDiscussionAccess(PostgresFileAccess()).file_facts(["public", "private", "deleted", "foreign"], reader)
    assert {file.file_id: readable for file, readable in facts} == {"public": True, "private": False}


def test_discussion_knowledge_facts_check_scope_active_state_and_readability(records):
    """IssueDiscussionAccess.knowledge_facts returns active, local Knowledge and read access."""
    records.knowledge("public", visibility="public")
    records.knowledge("private", visibility="private")
    records.knowledge("deleted", visibility="public", status="deleted")
    records.knowledge("foreign", workspace=records.other, visibility="public")
    reader = IssueAttachmentReader("human", "reader@example.test", "member")
    with open_read_scope(records.db, records.workspace.id):
        facts = PostgresIssueDiscussionAccess(PostgresFileAccess()).knowledge_facts(["public", "private", "deleted", "foreign"], reader)
    assert {entry.id: readable for entry, readable in facts} == {"public": True, "private": False}


def test_bot_room_links_use_the_named_room_and_ignore_missing_names(records):
    """Issues.link_room links the bot's room regardless of visibility or membership."""
    issue = records.card("card", 1, title="Review stock")
    private = Channel(workspace_id=records.workspace.id, name="owner-only", status="active", visibility="private",
                      owner_email="owner@example.test")
    records.db.add(private)
    records.db.add(WorkspaceMember(workspace_id=records.workspace.id, agent_name="nok"))
    records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        links = PostgresIssues()
        links.link_room(issue, "unknown-room", bot=True)
        assert records.db.scalars(select(IssueThread)).all() == []
        links.link_room(issue, "owner-only", bot=True)
        records.db.flush()
        before = issue.updated_at
        links.link_room(issue, "owner-only", bot=True)
        records.db.flush()
    (link,) = records.db.scalars(select(IssueThread)).all()
    assert (link.issue_id, link.channel_id) == (issue.id, private.id)
    assert issue.updated_at > before
    assert records.db.get(ChannelMember, (private.id, "nok")) is None


def test_knowledge_facts_only_include_the_workspaces_records_and_report_private_or_deleted(records):
    """IssueAttachments.knowledge supplies existence, active state and readability."""
    for key, workspace, visibility, status in (
        ("private", records.workspace, "private", "active"),
        ("public", records.workspace, "public", "active"),
        ("deleted", records.workspace, "public", "deleted"),
        ("elsewhere", records.other, "public", "active"),
    ):
        records.db.add(KnowledgeEntry(id=key, workspace_id=workspace.id, slug=key, title=key, status=status,
                                      created_by="human:owner@example.test", owner="human:owner@example.test",
                                      visibility=visibility))
    records.db.flush()
    reader = IssueAttachmentReader("human", "reader@example.test", "member")
    adapter = PostgresIssueAttachments(PostgresFileRecords(), PostgresFileAccess())
    with open_read_scope(records.db, records.workspace.id):
        assert adapter.knowledge(["elsewhere"], reader) == adapter.knowledge(["missing"], reader) == []
        assert [(fact.active, fact.readable) for fact in adapter.knowledge(["deleted"], reader)] == [(False, None)]
        assert [(fact.active, fact.readable) for fact in adapter.knowledge(["private"], reader)] == [(True, False)]
        assert [(fact.active, fact.readable) for fact in adapter.knowledge(["public"], reader)] == [(True, True)]


def test_file_facts_only_include_local_files_and_do_not_publish_them(records):
    """IssueAttachments.files reports private and missing file facts without modifying them."""
    for key, workspace, visibility in (("private", records.workspace, "private"), ("elsewhere", records.other, "public")):
        records.db.add(FileRecord(id=key, workspace_id=workspace.id, filename=f"{key}.txt", size=1,
                                  content_type="text/plain", storage_key=key, visibility=visibility,
                                  uploaded_by="human:owner@example.test", owner="human:owner@example.test"))
    records.db.flush()
    reader = IssueAttachmentReader("human", "reader@example.test", "member")
    adapter = PostgresIssueAttachments(PostgresFileRecords(), PostgresFileAccess())
    with open_read_scope(records.db, records.workspace.id):
        assert adapter.files(["elsewhere"], reader) == adapter.files(["missing"], reader) == []
        (fact,) = adapter.files(["private"], reader)
        assert (fact.active, fact.readable, fact.file.visibility) == (True, False, "private")


@pytest.fixture
def signal_issue(records):
    author = IssueAuthor("human:ann@acme.test", "Ann")
    for name in ("ann", "ben"):
        user = User(email=f"{name}@acme.test", display_name=name.title())
        records.db.add(user)
        records.db.flush()
        records.db.add(WorkspaceMembership(workspace_id=records.workspace.id, user_id=user.id, role="member"))
    issue = records.card("card", 1, title="Fix login", assignee="human:ben@acme.test", description="Owner: @ben@acme.test")
    issue.created_by = author.source
    return issue, author


def test_issue_activity_addresses_mentions_and_collapses_repeated_follower_signals(records, signal_issue):
    """IssueSignals.activity sends personal mentions and updates a follower's unread issue row."""
    issue, author = signal_issue
    signals = PostgresIssueSignals()
    with open_read_scope(records.db, records.workspace.id):
        signals.activity(issue, author, "@ben@acme.test can you take a look? `@ann@acme.test`", "commented on")
        signals.activity(issue, author, "First pass done", "commented on")
        signals.activity(issue, author, "Second pass done", "commented on")
        signals.activity(issue, IssueAuthor("human:ben@acme.test", "Ben"), "On it", "commented on")
    rows = records.db.scalars(select(NotificationRecord)).all()
    assert {(row.recipient_email, row.kind, row.title, row.message) for row in rows} == {
        ("ben@acme.test", "mention", "Ann mentioned you in Fix login", "@Ben can you take a look?"),
        ("ben@acme.test", "issue", "Ann commented on Fix login", "Second pass done"),
        ("ann@acme.test", "issue", "Ben commented on Fix login", "On it"),
    }
    assert {(row.channel_name, row.is_read) for row in rows} == {("issue:card", False)}
    bot_issue = records.card("bot", 2, title="Review stock", assignee="human:ben@acme.test")
    bot_issue.created_by = "openagents:nok"
    with open_read_scope(records.db, records.workspace.id):
        signals.activity(bot_issue, IssueAuthor("openagents:nok", "นก"), "Stock checked. @nok", "commented on")
    (notice,) = records.db.scalars(select(NotificationRecord).where(NotificationRecord.channel_name == "issue:bot")).all()
    assert (notice.recipient_email, notice.title) == ("ben@acme.test", "นก commented on Review stock")


def test_result_shared_addresses_followers_with_the_result_author(records, signal_issue):
    """IssueDiscussionSignals.result_shared notifies the follower under the result author's name."""
    issue, sharer = signal_issue
    with open_read_scope(records.db, records.workspace.id):
        PostgresIssueSignals().result_shared(issue, sharer, IssueAuthor("openagents:nok", "Nok"), "Found the fix")
        records.db.commit()
    (notice,) = records.db.scalars(select(NotificationRecord)).all()
    assert (notice.recipient_email, notice.channel_name, notice.title, notice.message, notice.created_by, notice.is_read) == (
        "ben@acme.test", "issue:card", "Nok shared a result in Fix login", "Found the fix", sharer.source, False,
    )


@pytest.mark.parametrize(("method", "expected_kind", "title"), [
    ("mentioned", "mention", "Ann mentioned you in Fix login"),
    ("assigned", "issue", "Ann assigned you Fix login"),
    ("participants_added", "issue", "Ann added you to Fix login"),
    ("status_changed", "issue", "Ann updated Fix login"),
], ids=["IssueSignals.mentioned", "IssueSignals.assigned", "IssueDiscussionSignals.participants_added", "IssueSignals.status_changed"])
def test_issue_signal_is_addressed(records, signal_issue, method, expected_kind, title):
    """Send one signal through the named driven-port method for each case."""
    issue, author = signal_issue
    args = {"participants_added": ({"ben@acme.test"},), "status_changed": ("paused",)}
    if method == "status_changed":
        records.db.add(NotificationRecord(id="existing", workspace_id=records.workspace.id, kind="issue",
                                          channel_name="issue:card", recipient_email="ben@acme.test",
                                          created_by=author.source, title="Before", message="First pass done"))
        records.db.flush()
    with open_read_scope(records.db, records.workspace.id):
        getattr(PostgresIssueSignals(), method)(issue, author, *args.get(method, ()))
    (row,) = records.db.scalars(select(NotificationRecord)).all()
    assert (row.recipient_email, row.kind, row.title, row.channel_name) == ("ben@acme.test", expected_kind, title, "issue:card")
    if method == "status_changed":
        assert (row.id, row.message) == ("existing", "open → paused")
