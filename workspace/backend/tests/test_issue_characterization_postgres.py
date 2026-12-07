"""PostgreSQL serialization for the existing Issues routes."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.models import Channel, EventRecord, Issue, IssueComment, Workspace
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_issue_characterization import comment, create, url
from tests.test_visibility import no_push  # noqa: F401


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


def test_issue_numbers_are_allocated_after_the_workspace_lock(client, db, pg, workspace, sign_in):
    author = sign_in(workspace, "author")
    create(client, workspace, author, "Already filed")

    with ThreadPoolExecutor(max_workers=2) as workers:
        with pg.begin() as blocker:
            blocker.execute(select(Workspace.id).where(Workspace.id == workspace["id"]).with_for_update())
            first = workers.submit(create, client, workspace, author, "First contender")
            second = workers.submit(create, client, workspace, author, "Second contender")
            wait_for_request_locks(pg, "workspaces", 2, first, second)
            assert db.scalars(select(Issue.number).where(Issue.workspace_id == workspace["id"])).all() == [1]
        results = [first.result(timeout=10), second.result(timeout=10)]
    assert sorted(result["number"] for result in results) == [2, 3]
    rows = db.execute(select(Issue.number, Issue.title).where(Issue.workspace_id == workspace["id"])).all()
    assert set(rows) == {(1, "Already filed"), *((result["number"], result["title"]) for result in results)}


def test_two_http_result_copies_serialize_on_the_issue_and_share_a_receipt(client, db, pg, workspace, sign_in):
    """The second request finds the stored copy under the row lock, before attempting an insert."""
    author = sign_in(workspace, "author")
    issue = create(client, workspace, author)
    room = Channel(workspace_id=workspace["id"], name="historical-work", visibility="public")
    db.add(room)
    db.add(EventRecord(id="source-room-message", network_id=workspace["id"], target="channel/historical-work",
                       source="openagents:agent-alpha", type="workspace.message.posted", timestamp=100,
                       payload={"content": "Results from work", "message_type": "chat"}))
    db.commit()
    saved(client.post(url(workspace, f"/{issue['id']}/links"), headers=author, json={"channel_name": room.name}))
    with ThreadPoolExecutor(max_workers=2) as workers:
        with pg.begin() as blocker:
            blocker.execute(select(Issue.id).where(Issue.id == issue["id"]).with_for_update())
            requests = [
                workers.submit(comment, client, workspace, identifier, author, "", source_event_id="source-room-message")
                for identifier in (issue["number"], issue["id"])
            ]
            wait_for_request_locks(pg, "issues", 2, *requests)
            assert db.scalars(select(IssueComment.id).where(IssueComment.issue_id == issue["id"])).all() == []
        first, second = [saved(request.result(timeout=10)) for request in requests]
    assert first == second
    (row,) = db.scalars(select(IssueComment).where(IssueComment.issue_id == issue["id"])).all()
    assert (row.id, row.kind, row.source_event_id) == (first["id"], "result", "source-room-message")
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(IssueComment(issue_id=issue["id"], kind="result", author="openagents:agent-alpha",
                            source_event_id="source-room-message", content="Duplicate"))
        db.flush()
