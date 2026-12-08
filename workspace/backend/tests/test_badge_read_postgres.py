"""The queries that supply each person's APNs badge."""

from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.notifications import PostgresNotifications
from app.models import NotificationRecord, Workspace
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
