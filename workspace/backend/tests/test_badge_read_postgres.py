"""The queries that supply each person's APNs badge."""

from app.infrastructure.postgres.approvals import PostgresApprovals
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.notifications import PostgresNotifications
from app.models import ApprovalRequest, NotificationRecord, Workspace
from tests.postgres_helpers import pg  # noqa: F401


def test_badge_unread_counts_each_recipients_mentions_and_dms(db):
    """Notifications.badge_unread selects the requested person's unread signals."""
    workspace = Workspace(name="Badge")
    db.add(workspace)
    db.flush()
    db.add_all([
        NotificationRecord(workspace_id=workspace.id, created_by="human:x@acme.test", title="t", message="m",
                           recipient_email=email, kind=kind, is_read=False, status="active")
        for email, kind in (("mia@acme.test", "mention"), ("mia@acme.test", "dm"), ("adam@acme.test", "mention"))
    ])
    db.commit()

    with open_read_scope(db, workspace.id):
        records = PostgresNotifications()
        assert records.badge_unread("mia@acme.test") == 2
        assert records.badge_unread("adam@acme.test") == 1

def test_badge_pending_counts_distinct_requests_across_workspaces_even_if_the_notice_was_read(db):
    """NotificationApprovalStatuses.badge_pending counts two pending approvals across Workspaces once each."""
    first = Workspace(name="First badge workspace")
    second = Workspace(name="Second badge workspace")
    db.add_all([first, second])
    db.flush()
    approvals = [ApprovalRequest(workspace_id=workspace.id, channel_name="general", requested_by="badge-bot",
                                 kind="external_send", action="Send", required_role="any", status="pending")
                 for workspace in (first, second)]
    db.add_all(approvals)
    db.flush()
    email = "badge-reviewer@issue.test"
    db.add_all([
        NotificationRecord(workspace_id=request.workspace_id, title="Request", message="Waiting",
                           created_by="badge-bot", kind="approval", action_ref=request.id,
                           recipient_email=email, status="dismissed", is_read=True)
        for request in approvals
    ])
    db.add(NotificationRecord(workspace_id=second.id, title="Duplicate", message="Waiting",
                              created_by="badge-bot", kind="approval", action_ref=approvals[1].id,
                              recipient_email=email))
    db.commit()

    with open_read_scope(db, first.id):
        port = PostgresApprovals()
        assert port.badge_pending(email) == 2
        assert port.badge_pending("other-reviewer@issue.test") == 0
        approvals[0].status = "rejected"
        db.commit()
        assert port.badge_pending(email) == 1


def test_badge_unread_includes_the_readers_dm_from_another_workspace(db):
    """Notifications.badge_unread includes the original incoming DM from a second Workspace."""
    first = Workspace(name="First badge workspace")
    second = Workspace(name="Second badge workspace")
    db.add_all([first, second])
    db.flush()
    email = "badge-reviewer@issue.test"
    db.add(NotificationRecord(workspace_id=second.id, title="Message", message="Hello",
                              created_by="human:author@issue.test", kind="dm", recipient_email=email))
    db.commit()

    with open_read_scope(db, first.id):
        assert PostgresNotifications().badge_unread(email) == 1
