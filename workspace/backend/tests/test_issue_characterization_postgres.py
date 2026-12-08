"""PostgreSQL serialization for issue number allocation and result copies."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.boundary.issues import issue_discussions
from app.business.issue_discussion import CommentDraft
from app.business.issues import IssueAttachmentReader, IssueAuthor
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.issues import PostgresIssues
from app.models import Channel, EventRecord, Issue, IssueBoard, IssueComment, IssueThread, Workspace
from tests.postgres_helpers import pg  # noqa: F401


def wait_for_request_locks(engine, table, count, *requests):
    """Wait for PostgreSQL to confirm blocked requests before releasing the row."""
    deadline = time.monotonic() + 5
    sql = text("""
        SELECT count(*) FROM pg_stat_activity
        WHERE datname = current_database() AND wait_event_type = 'Lock'
          AND query LIKE :table AND query LIKE '%FOR UPDATE%'
          AND cardinality(pg_blocking_pids(pid)) > 0
    """)
    with engine.connect() as observer:
        while time.monotonic() < deadline:
            for request in requests:
                if request.done():
                    pytest.fail(f"Request finished before waiting for the lock: {request.result()}")
            observer.execute(text("SELECT pg_stat_clear_snapshot()"))
            if observer.scalar(sql, {"table": f"%FROM {table}%"}) == count:
                return
            time.sleep(0.02)
    pytest.fail(f"PostgreSQL did not observe {count} issue request(s) waiting on {table}")


def test_issue_numbers_are_allocated_after_the_workspace_lock(db, pg):
    """Issues.highest_number locks the Workspace and includes all its boards in the maximum."""
    workspace = Workspace(name="Issue numbering")
    other = Workspace(name="Unrelated numbers")
    db.add_all([workspace, other])
    db.flush()
    workspace_id = str(workspace.id)
    other_id = str(other.id)
    board = IssueBoard(workspace_id=workspace_id, name="Shipping", created_by="human:author@issue.test")
    db.add(board)
    db.flush()
    with open_read_scope(db, other_id):
        assert PostgresIssues().highest_number() is None
    db.add_all([
        Issue(workspace_id=workspace_id, number=1, title="On Team", created_by="human:author@issue.test"),
        Issue(workspace_id=workspace_id, number=7, board_id=board.id, title="Already filed", created_by="human:author@issue.test"),
        Issue(workspace_id=other_id, number=99, title="Other Workspace", created_by="human:author@issue.test"),
    ])
    db.commit()

    def file_contender(title):
        with Session(pg) as writer, open_read_scope(writer, workspace_id):
            number = PostgresIssues().highest_number() + 1
            writer.add(Issue(workspace_id=workspace_id, number=number, title=title, created_by="human:author@issue.test"))
            writer.commit()
            return number, title

    with ThreadPoolExecutor(max_workers=2) as workers:
        with pg.begin() as blocker:
            blocker.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
            first = workers.submit(file_contender, "First contender")
            second = workers.submit(file_contender, "Second contender")
            wait_for_request_locks(pg, "workspaces", 2, first, second)
            assert set(db.scalars(select(Issue.number).where(Issue.workspace_id == workspace_id))) == {1, 7}
        results = [first.result(timeout=10), second.result(timeout=10)]
    assert sorted(number for number, _ in results) == [8, 9]
    rows = db.execute(select(Issue.number, Issue.title).where(Issue.workspace_id == workspace_id)).all()
    assert set(rows) == {(1, "On Team"), (7, "Already filed"), *results}


def test_issue_get_scopes_numbers_and_ids_and_locks_only_when_requested(db, pg):
    """Issues.get resolves only local IDs/numbers and takes a row lock for mutation."""
    local, foreign = Workspace(name="Issue reads"), Workspace(name="Other")
    db.add_all([local, foreign])
    db.flush()
    local_id, foreign_id = str(local.id), str(foreign.id)
    db.add_all([Issue(id="scoped-card", number=1, workspace_id=local_id, title="Local", created_by="human:author@test"),
                Issue(id="foreign-card", number=2, workspace_id=foreign_id, title="Other", created_by="human:author@test")])
    db.commit()
    with open_read_scope(db, local_id):
        adapter = PostgresIssues()
        assert adapter.get(1).id == adapter.get("1").id == adapter.get("scoped-card").id == "scoped-card"
        assert adapter.get("2") is None and adapter.get("foreign-card") is None
        query = select(Issue.id).where(Issue.id == "scoped-card").with_for_update(nowait=True)
        with pg.connect() as writer:
            assert writer.scalar(query) == "scoped-card"
        assert adapter.get("1", lock=True).id == "scoped-card"
        with pg.connect() as writer, pytest.raises(OperationalError) as refusal:
            writer.execute(query)
        assert refusal.value.orig.pgcode == "55P03"
    db.rollback()
    with open_read_scope(db, foreign_id):
        assert PostgresIssues().get(2).id == "foreign-card"


@pytest.mark.smoke
def test_two_result_copies_serialize_on_the_issue_and_share_a_receipt(db, pg):
    """Issues.get and IssueDiscussionStore.copied serialize result copies of the same source."""
    author = IssueAuthor("human:author@issue.test", "Author")
    workspace = Workspace(name="Issue copy lock")
    db.add(workspace)
    db.flush()
    workspace_id = str(workspace.id)
    issue = Issue(id="issue", number=1, workspace_id=workspace_id, title="Inspect checkout", created_by=author.source)
    room = Channel(workspace_id=workspace_id, name="historical-work", visibility="public")
    db.add_all([issue, room])
    db.flush()
    db.add(IssueThread(issue_id="issue", channel_id=room.id))
    db.add(EventRecord(id="source-room-message", network_id=workspace_id, target="channel/historical-work",
                       source="openagents:agent-alpha", type="workspace.message.posted", timestamp=100,
                       payload={"content": "Results from work", "message_type": "chat"}))
    db.commit()

    def copy(key):
        reader = IssueAttachmentReader("human", "author@issue.test", "member")
        with Session(pg) as writer, issue_discussions(writer, workspace_id) as discussions:
            return discussions.copy_linked_result(key, author, reader, "source-room-message", CommentDraft("")).comment

    with ThreadPoolExecutor(max_workers=2) as workers:
        with pg.begin() as blocker:
            blocker.execute(select(Issue.id).where(Issue.id == "issue").with_for_update())
            requests = [workers.submit(copy, key) for key in ("1", "issue")]
            wait_for_request_locks(pg, "issues", 2, *requests)
            assert db.scalars(select(IssueComment.id).where(IssueComment.issue_id == "issue")).all() == []
        first, second = [request.result(timeout=10) for request in requests]
    assert first == second
    (row,) = db.scalars(select(IssueComment).where(IssueComment.issue_id == "issue")).all()
    assert (row.id, row.kind, row.source_event_id) == (first["id"], "result", "source-room-message")
    assert db.get(Issue, "issue").status == "open"
