"""Stored-row contract tests for the Approval and Notification driven ports."""

from datetime import timedelta

import pytest
from sqlalchemy.orm import Session

from app.business.approvals import ApprovalMessage, ApprovalQuery
from app.business.notifications import NotificationAudience, NotificationInsert, NotificationQuery
from app.infrastructure.postgres.approvals import PostgresApprovalMessages, PostgresApprovals
from app.infrastructure.postgres.conversations import PostgresMessages, PostgresUnitOfWork, open_read_scope
from app.infrastructure.postgres.notifications import PostgresNotifications
from app.models import ApprovalRequest, EventRecord, NotificationRecord, Workspace
from tests.fakes.notifications import CUTOFF


READER = "reviewer@example.test"
YESTERDAY = CUTOFF - timedelta(days=1)
TOMORROW = CUTOFF + timedelta(days=1)


@pytest.fixture
def spaces(db):
    primary, foreign = Workspace(name="Primary"), Workspace(name="Foreign")
    db.add_all([primary, foreign])
    db.commit()
    return primary.id, foreign.id


def _approval(workspace, id, **changes):
    attrs = {
        "workspace_id": workspace, "id": id, "requested_by": "alpha", "channel_name": "engineering",
        "kind": "deploy", "action": "Publish release", "status": "pending", "created_at": CUTOFF,
        "assignee_email": READER,
    }
    return ApprovalRequest(**(attrs | changes))


def _notice(workspace, id, **changes):
    attrs = {
        "id": id, "workspace_id": workspace, "title": "Release", "message": "Ready", "created_by": "openagents:alpha",
        "recipient_email": READER, "channel_name": "engineering", "kind": "approval",
        "status": "active", "is_read": False, "created_at": CUTOFF,
    }
    return NotificationRecord(**(attrs | changes))


def test_approval_messages_prepare_persists_partial_vote_without_recipients(db, spaces):
    """ApprovalMessages.prepare marks a partial vote notice as needing no response."""
    workspace = db.get(Workspace, spaces[0])
    approvals = PostgresApprovalMessages(rooms=None, open_room_scope=None, schedule=None)
    draft = ApprovalMessage(f"human:{READER}", "engineering", {
        "message_type": "approval", "content": "Approval recorded. Waiting for the remaining reviewers.",
    }, "partial-approval")
    notice = approvals.prepare(workspace, draft)
    work = PostgresUnitOfWork(None)

    with open_read_scope(db, workspace.id):
        PostgresMessages(work).append_notice(notice)
        work.commit()

    with Session(db.get_bind()) as reader:
        assert reader.get(EventRecord, notice.id).metadata_ == {
            "approval_id": "partial-approval", "target_agents": ["__no_response__"],
        }


def test_approval_page_filters_committed_rows_then_applies_order_and_limit(db, spaces):
    """Approvals.page filters by Workspace, status, room, kind and assignee before paging."""
    ws, another = spaces
    db.add_all([
        _approval(ws, "latest", created_at=TOMORROW),
        _approval(ws, "earliest", created_at=YESTERDAY),
        _approval(ws, "finished", status="approved"),
        _approval(ws, "wrong-room", channel_name="design"),
        _approval(ws, "wrong-kind", kind="external_send"),
        _approval(ws, "wrong-assignee", assignee_email="other@example.test"),
        _approval(another, "foreign"),
    ])
    db.commit()

    with open_read_scope(db, ws):
        records = PostgresApprovals()
        recent = records.page(ws, ApprovalQuery("pending", "engineering", "deploy", READER, 50))
        capped = records.page(ws, ApprovalQuery("pending", "engineering", "deploy", READER, 1))
        unrestricted = records.page(ws, ApprovalQuery(None, None, None, None, 50))

    assert [row.id for row in recent] == ["latest", "earliest"]
    assert [row.id for row in capped] == ["latest"]
    assert {row.id for row in unrestricted} == {
        "latest", "earliest", "finished", "wrong-room", "wrong-kind", "wrong-assignee",
    }


def test_pending_approval_counts_are_per_requested_bot_and_workspace(db, spaces):
    """Approvals.pending_by_agent counts all that Workspace's pending rows, independent of the list filters."""
    ws, another = spaces
    db.add_all([
        _approval(ws, "alpha-one"),
        _approval(ws, "alpha-two", channel_name="design"),
        _approval(ws, "beta", requested_by="beta"),
        _approval(ws, "resolved", status="approved"),
        _approval(another, "foreign"),
    ])
    db.commit()

    with open_read_scope(db, ws):
        assert PostgresApprovals().pending_by_agent(ws) == {"alpha": 2, "beta": 1}


def test_notification_page_scopes_audience_filters_and_orders_before_paging(db, spaces):
    """Notifications.page applies Workspace, recipient, private room, status and read filters before offset and limit."""
    ws, another = spaces
    db.add_all([
        _notice(ws, "newest", recipient_email=None, channel_name=None, kind=None, created_at=TOMORROW),
        _notice(ws, "mine"),
        _notice(ws, "oldest", created_at=YESTERDAY),
        _notice(ws, "not-mine", recipient_email="somebody@example.test", created_at=TOMORROW),
        _notice(ws, "hidden", channel_name="secret", created_at=TOMORROW),
        _notice(ws, "dismissed", status="dismissed", created_at=TOMORROW),
        _notice(ws, "read", is_read=True, created_at=TOMORROW),
        _notice(ws, "signal", kind="mention", created_at=TOMORROW),
        _notice(another, "foreign", created_at=TOMORROW),
    ])
    db.commit()
    audience = NotificationAudience(READER, frozenset({"secret"}), None, None, ())

    with open_read_scope(db, ws):
        notes = PostgresNotifications()
        rows = notes.page(ws, NotificationQuery("active", False, 10, 0, ()), audience)
        middle = notes.page(ws, NotificationQuery("active", False, 1, 1, ()), audience)

    assert [row.id for row in rows] == ["newest", "mine", "oldest"]
    assert [row.id for row in middle] == ["mine"]


def test_notification_unread_count_applies_cutoff_only_to_personal_signals(db, spaces):
    """Notifications.unread_count retains old approvals but excludes old, hidden or foreign signals."""
    ws, another = spaces
    db.add_all([
        _notice(ws, "old-approval", created_at=YESTERDAY),
        _notice(ws, "new-signal", kind="mention", created_at=TOMORROW),
        _notice(ws, "old-signal", kind="mention", created_at=YESTERDAY),
        _notice(ws, "hidden-signal", kind="mention", channel_name="secret"),
        _notice(ws, "read-signal", kind="mention", is_read=True),
        _notice(ws, "dismissed-signal", kind="mention", status="dismissed"),
        _notice(ws, "other-recipient", kind="mention", recipient_email="other@example.test"),
        _notice(ws, "unaddressed", kind="mention", recipient_email=None),
        _notice(ws, "excluded-kind", kind="dm"),
        _notice(another, "foreign", kind="mention"),
    ])
    db.commit()
    audience = NotificationAudience(READER, frozenset({"secret"}), READER, CUTOFF, ("approval", "mention"))

    with open_read_scope(db, ws):
        assert PostgresNotifications().unread_count(ws, audience) == 2


def test_notification_insert_preserves_fields_and_defaults_to_unread(db, spaces):
    """NotificationWrites.insert stores the supplied notice with the unread default."""
    ws, _ = spaces
    details = NotificationInsert(ws, "openagents:alpha", "Task completed", "Ready", "normal",
                                 "task-1", "thread", "/now", READER, "approval", "approval-1")

    with open_read_scope(db, ws):
        result = PostgresNotifications().insert(details)
        notice_id = result.id
        db.commit()

    with Session(db.get_bind()) as reader:
        row = reader.get(NotificationRecord, notice_id)
        assert (row.workspace_id, row.created_by, row.title, row.message, row.channel_name) == (
            ws, "openagents:alpha", "Task completed", "Ready", "task-1",
        )
        assert (row.thread_id, row.link_url, row.recipient_email, row.kind, row.action_ref) == (
            "thread", "/now", READER, "approval", "approval-1",
        )
        assert row.is_read is False and row.read_at is None


def test_notification_locate_returns_exact_id_and_own_workspace(db, spaces):
    """Notifications.locate resolves the exact row, its own Workspace and an absent id."""
    ws, another = spaces
    db.add_all([_notice(ws, "a", message="first"), _notice(another, "b", message="staging is live")])
    db.commit()

    with open_read_scope(db, ws):
        records = PostgresNotifications()
        row, workspace = records.locate("b")
        assert (row.id, row.message, workspace.id) == ("b", "staging is live", another)
        assert records.locate("missing") == (None, None)
