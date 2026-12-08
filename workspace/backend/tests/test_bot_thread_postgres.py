"""PostgreSQL coverage of bot thread history."""

from dataclasses import replace
from uuid import uuid4

from app.business.conversations import DirectHistory, HistoryAnchor, HistorySelection, SnapshotHistory
from app.infrastructure.postgres.conversations import PostgresMessages, PostgresUnitOfWork, open_read_scope
from app.models import EventRecord
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_dots import (  # noqa: F401
    chatgpt, quiet_side_effects, session_secret, thread_read,
    test_read_thread_with_an_id_from_another_thread_returns_full_page,
)


def test_direct_history_window_keeps_its_cutoff_and_snapshot_at_a_nonzero_offset(db):
    """Messages.page returns each eligible direct message once across offsets."""
    workspace_id = str(uuid4())
    sender, recipient = "human:reader@example.test", "openagents:dot"

    def message(event_id, timestamp, source=sender, target=recipient):
        return EventRecord(id=event_id, network_id=workspace_id, type="workspace.message.posted",
                           source=source, target=target, visibility="direct", timestamp=timestamp,
                           payload={"content": event_id, "message_type": "chat"})

    db.add_all([
        message("older", 100),
        message("tie-a", 200),
        message("tie-anchor", 200),
        message("tie-z", 200, recipient, sender),
        message("newer", 250, recipient, sender),
        message("newest", 300),
        message("addressed", 350),
    ])
    db.commit()

    messages = PostgresMessages(PostgresUnitOfWork(None))
    selection = HistorySelection(exclude_routing=True, unrecalled=True, participant_senders=True)
    window = SnapshotHistory(before=400, limit=2, offset=0, exclude_message="addressed",
                             after=HistoryAnchor(200, "tie-anchor"))

    def read_ids(offset):
        request = DirectHistory(sender, recipient, replace(window, offset=offset))
        with open_read_scope(db, workspace_id):
            return [row.id for row in messages.page(request, selection).rows]

    first = read_ids(0)
    assert first == ["newest", "newer"]
    db.add(message("after-snapshot", 450))
    db.commit()
    second = read_ids(len(first))
    assert second == ["tie-z"]
    assert read_ids(len(first) + len(second)) == []
