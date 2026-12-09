"""PostAudienceFacts against the database."""
from datetime import datetime, timezone

from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.post_audience import PostgresPostAudienceFacts
from app.models import NotificationRecord

ADAM, MIA = "adam@acme.test", "mia@acme.test"


def test_unread_dm_is_the_latest_unread_notice_and_none_once_read(db, workspace):
    # Row 31 of the skipped cases: once the recipient reads it, the next DM is a new notice.
    db.add(NotificationRecord(id="first", workspace_id=workspace["id"], created_by=f"human:{MIA}", title="t",
                              message="first", kind="dm", recipient_email=ADAM,
                              created_at=datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)))
    db.commit()
    with open_read_scope(db, workspace["id"]):
        assert PostgresPostAudienceFacts().unread_dm(ADAM, f"human:{MIA}").id == "first"
    db.get(NotificationRecord, "first").is_read = True
    db.commit()
    with open_read_scope(db, workspace["id"]):
        assert PostgresPostAudienceFacts().unread_dm(ADAM, f"human:{MIA}") is None
