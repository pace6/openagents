from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.business.issues import IssueAttachmentReader, IssueAuthor, IssueFilter, IssueListQuery
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileAccess, PostgresFileRecords
from app.infrastructure.postgres.issue_discussion import PostgresIssueDiscussionStore
from app.infrastructure.postgres.issues import PostgresIssueAttachments, PostgresIssueBoards, PostgresIssueSignals, PostgresIssues
from app.models import Channel, EventRecord, FileRecord, Issue, IssueBoard, IssueComment, IssueThread, KnowledgeEntry, NotificationRecord, User, Workspace, WorkspaceMembership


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

    return SimpleNamespace(db=db, workspace=first, other=second, board=board, card=card)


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
    records.card("another-workspace", 1, workspace=records.other, title="100%_ready",
                 assignee="human:reader@example.test")
    with open_read_scope(records.db, records.workspace.id):
        issues = PostgresIssues()
        filters = IssueFilter(active=True, assignees=("human:reader@example.test",), text="%_ready")
        first = issues.find(IssueListQuery(filters, 0, 1), None)
        second = issues.find(IssueListQuery(filters, first.next_offset, 1), None)
        assert (first.issues, first.next_offset, second.issues, second.next_offset) == ([b], 1, [a], None)
        team = issues.find(IssueListQuery(IssueFilter("team", status="open", text="ready"), 0, 10), None)
        shipping = issues.find(IssueListQuery(IssueFilter("shipping"), 0, 10), records.board.id)
        unassigned = issues.find(IssueListQuery(IssueFilter(unassigned=True, active=True), 0, 10), None)
        assert team.issues == [c, a] and shipping.issues == [b]
        assert [item.id for item in unassigned.issues] == ["team-null-assignee", c.id]
        assert issues.find(IssueListQuery(IssueFilter(assignees=("openagents:scout",)), 0, 10), None).issues == [bot]
        assert issues.find(IssueListQuery(IssueFilter(assignees=("human:nobody@test",)), 0, 10), None).issues == []
        closed = issues.find(IssueListQuery(IssueFilter(status="closed", text="100%"), 0, 10), None)
        assert [item.id for item in closed.issues] == ["team-closed"]
        assert [item.id for item in issues.find(IssueListQuery(IssueFilter(status="paused"), 0, 10), None).issues] == ["team-paused"]
        assert issues.find(IssueListQuery(IssueFilter(status="verifying"), 0, 10), None).issues == [b]
        assert issues.find(IssueListQuery(IssueFilter(text="not here"), 0, 10), None).issues == []


def test_get_by_number_or_id_stays_in_the_workspace(records):
    """Issues.get resolves a short number or a full ID in the scoped workspace."""
    local = records.card("local", 1, title="One")
    other = records.card("other", 1, workspace=records.other, title="Foreign")
    with open_read_scope(records.db, records.workspace.id):
        issues = PostgresIssues()
        assert issues.get(1) is issues.get("1") is issues.get(local.id) is local
        assert issues.get("2") is None and issues.get(other.id) is None
    with open_read_scope(records.db, records.other.id):
        assert PostgresIssues().get("1") is other


def test_highest_number_is_scoped_across_boards(records):
    """Issues.highest_number includes custom boards and excludes a second workspace."""
    records.card("one", 1, title="One")
    records.card("two", 2, title="Two", board_id=records.board.id)
    with open_read_scope(records.db, records.other.id):
        assert PostgresIssues().highest_number() is None
    records.card("other", 1, workspace=records.other, title="Foreign")
    with open_read_scope(records.db, records.workspace.id):
        assert PostgresIssues().highest_number() == 2
    with open_read_scope(records.db, records.other.id):
        assert PostgresIssues().highest_number() == 1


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
        PostgresIssueDiscussionStore().append(issue, IssueAuthor("human:bob-id", "Bob"), "Let's discuss", ["shot"], None)
        records.db.commit()
    (comment,) = records.db.scalars(select(IssueComment)).all()
    assert (comment.author, comment.author_name, comment.content, comment.kind, comment.file_ids) == (
        "human:bob-id", "Bob", "Let's discuss", "comment", ["shot"],
    )
    assert comment.created_at is not None


def test_append_with_an_empty_source_event_breaks_the_reference(records):
    """IssueDiscussionStore.append cannot persist an empty foreign event id."""
    issue = records.card("card", 1, title="Review stock")
    with open_read_scope(records.db, records.workspace.id):
        with pytest.raises(IntegrityError), records.db.begin_nested():
            PostgresIssueDiscussionStore().append(issue, IssueAuthor("human:bob-id", "Bob"), "A plain comment", [], "")
            records.db.flush()
    assert records.db.scalars(select(IssueComment)).all() == []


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
                                content="Check this", created_at=at))
    records.db.flush()
    store = PostgresIssueDiscussionStore()
    with open_read_scope(records.db, records.workspace.id):
        assert [row["id"] for row in store.discussion(issue, [work, chat])] == ["a-reply", "b-note"]
        records.db.add(IssueComment(id="c-result", issue_id=issue.id, author="openagents:agent-alpha",
                                    kind="result", source_event_id="a-reply", content="a-reply", created_at=at))
        records.db.flush()
        result = store.discussion(issue, [work, chat])
    assert [row["id"] for row in result] == ["b-note", "c-result"]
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


def test_bot_room_links_use_the_named_room_and_ignore_missing_names(records):
    """Issues.link_room links the bot's room regardless of visibility or membership."""
    issue = records.card("card", 1, title="Review stock")
    private = Channel(workspace_id=records.workspace.id, name="owner-only", status="active", visibility="private",
                      owner_email="owner@example.test")
    records.db.add(private)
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


def test_issue_bot_activity_signals_the_human_assignee_with_the_bots_display_name(records, signal_issue):
    """IssueSignals.activity preserves a bot speaker's label in the assignee's notice."""
    issue, _ = signal_issue
    issue.created_by = "openagents:nok"
    issue.title = "Review stock"
    with open_read_scope(records.db, records.workspace.id):
        PostgresIssueSignals().activity(issue, IssueAuthor("openagents:nok", "นก"), "Stock checked. @nok", "commented on")
    (row,) = records.db.scalars(select(NotificationRecord)).all()
    assert (row.recipient_email, row.channel_name, row.title) == ("ben@acme.test", "issue:card", "นก commented on Review stock")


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
