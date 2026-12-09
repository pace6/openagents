"""Committed inbox writes and its two independent scope lookups."""

from datetime import datetime, timezone

import pytest
from sqlalchemy.orm import Session

from app.business.approvals import ApprovalQuery
from app.business.notifications import NotificationViewer
from app.infrastructure.postgres.approvals import PostgresApprovals
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.notifications import PostgresNotificationAccess, PostgresNotifications
from app.models import ApprovalRequest, Channel, NotificationRecord, Workspace
from app.services.access_model import Principal
from tests.postgres_helpers import pg  # noqa: F401


REVIEWER = "reviewer@issue.test"
READ_AT = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


def _workspace(db):
    workspace = Workspace(name="Review")
    db.add(workspace)
    db.flush()
    return workspace.id


def _notice(wid, id, kind, channel=None):
    return NotificationRecord(id=id, workspace_id=wid, created_by="openagents:declared-agent",
                              title="Request", message="Review this", kind=kind,
                              channel_name=channel, recipient_email=REVIEWER)


def test_mark_all_read_includes_hidden_inbox_but_leaves_the_signals(db, pg):
    """Notifications.mark_all_read is Workspace-wide for inbox items and ignores personal signals."""
    wid = _workspace(db)
    db.add_all([_notice(wid, "visible", "approval", "general"),
                _notice(wid, "hidden", "approval", "restricted"),
                _notice(wid, "signal", "mention")])
    db.commit()

    with open_read_scope(db, wid):
        assert PostgresNotifications().mark_all_read(wid, READ_AT) == 2
        db.commit()

    with Session(pg) as reader:
        assert reader.get(NotificationRecord, "hidden").is_read
        assert not reader.get(NotificationRecord, "signal").is_read


def test_mark_read_persists_the_selected_signal_and_timestamp(db, pg):
    """Notifications.mark_read writes the row's read state and time."""
    wid = _workspace(db)
    signal = _notice(wid, "signal", "mention")
    db.add(signal)
    db.commit()

    with open_read_scope(db, wid):
        PostgresNotifications().mark_read(signal, READ_AT)
        db.commit()

    with Session(pg) as reader:
        saved = reader.get(NotificationRecord, signal.id)
        assert saved.is_read and saved.read_at is not None


def test_dismiss_persists_the_selected_inbox_item_status(db, pg):
    """Notifications.dismiss persists the dismissed status of the requested row."""
    wid = _workspace(db)
    notice = _notice(wid, "approval-notice", "approval")
    db.add(notice)
    db.commit()

    with open_read_scope(db, wid):
        PostgresNotifications().dismiss(notice)
        db.commit()

    with Session(pg) as reader:
        assert reader.get(NotificationRecord, notice.id).status == "dismissed"


def test_reader_without_a_private_room_membership_cannot_list_its_notices(db):
    """NotificationAccess.hidden_rooms identifies the private room even for a named recipient."""
    wid = _workspace(db)
    db.add_all([Channel(workspace_id=wid, name="general", visibility="public"),
                Channel(workspace_id=wid, name="restricted", visibility="private", owner_email="room-owner@issue.test")])
    db.commit()
    principal = Principal("human", email=REVIEWER, role="admin", workspace_id=wid)

    with open_read_scope(db, wid, viewer=principal):
        assert PostgresNotificationAccess().hidden_rooms(wid, NotificationViewer(True, REVIEWER)) == {"restricted"}


def test_inbox_approval_status_tracks_the_rejected_approval(db, pg):
    """NotificationApprovalStatuses.statuses reads the currently committed approval verdict."""
    wid = _workspace(db)
    record = ApprovalRequest(id="approval", workspace_id=wid, channel_name="restricted",
                             requested_by="declared-agent", kind="external_send", action="Send", status="pending")
    db.add(record)
    db.commit()
    with open_read_scope(db, wid):
        approvals = PostgresApprovals()
        assert approvals.statuses(wid, ["approval"]) == {"approval": "pending"}
        db.commit()
        with Session(pg) as writer:
            writer.get(ApprovalRequest, "approval").status = "rejected"
            writer.commit()
        assert approvals.statuses(wid, ["approval"]) == {"approval": "rejected"}

@pytest.fixture
def private_read(db):
    wid = _workspace(db)
    db.add(Channel(workspace_id=wid, name="restricted-review", visibility="private", owner_email=REVIEWER))
    db.add(ApprovalRequest(id="approval", workspace_id=wid, channel_name="restricted-review",
                           requested_by="declared-agent", kind="external_send", action="Send", status="pending"))
    db.commit()
    principal = Principal("human", email="outsider@issue.test", role="viewer", workspace_id=wid)
    return wid, principal


def test_approval_list_keeps_the_workspace_viewers_private_room_approval(db, private_read):
    """Approvals.page uses Workspace scope for approvals that originated in a private room."""
    wid, principal = private_read
    with open_read_scope(db, wid, viewer=principal):
        rows = PostgresApprovals().page(wid, ApprovalQuery(None, None, None, None, 50))
        assert [row.id for row in rows] == ["approval"]


def test_approval_detail_keeps_the_workspace_viewers_private_room_approval(db, private_read):
    """Approvals.get resolves the same private-room request for a Workspace viewer."""
    wid, principal = private_read
    with open_read_scope(db, wid, viewer=principal):
        assert PostgresApprovals().get(wid, "approval").id == "approval"


def test_pending_approvals_in_retired_room_leave_the_other_room_alone(db, pg):
    """Approvals.in_rooms limits the retirement read to pending approvals in the requested room."""
    wid = _workspace(db)
    common = dict(workspace_id=wid, requested_by="agent-alpha", kind="external_send", action="Review report")
    db.add_all([
        ApprovalRequest(id="work-approval", channel_name="issue-work-review", status="pending", **common),
        ApprovalRequest(id="other-approval", channel_name="general", status="pending", **common),
    ])
    db.commit()
    with open_read_scope(db, wid):
        assert [row.id for row in PostgresApprovals().in_rooms(wid, ["issue-work-review"])] == ["work-approval"]


def test_dismiss_issue_persists_the_retired_rooms_approval_notice_state(db, pg):
    """NotificationWrites.dismiss_issue dismisses notices for the retired issue room."""
    wid = _workspace(db)
    db.add(_notice(wid, "issue-approval", "approval", "issue-work-review"))
    db.commit()
    with open_read_scope(db, wid):
        PostgresNotifications().dismiss_issue(wid, "issue", ["issue-work-review"])
        db.commit()
    with Session(pg) as reader:
        assert reader.get(NotificationRecord, "issue-approval").status == "dismissed"
