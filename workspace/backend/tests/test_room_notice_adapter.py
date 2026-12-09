"""Room notice persistence on the posting connection."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.business.room_messages import RoomNotice
from app.infrastructure.postgres.conversations import PostgresMessages, PostgresUnitOfWork, open_read_scope
from app.models import EventRecord, Workspace


def test_stage_notice_saves_the_quiet_denial_in_the_caller_transaction(db, engine):
    """RoomNoticeStore.stage_notice flushes one quiet notice and leaves the commit to the caller."""
    workspace = Workspace(name="Room notice")
    db.add(workspace)
    db.commit()
    workspace_id = workspace.id
    trigger_id = "room-message"
    notice = RoomNotice("You cannot ask agent-private in this room.", "agent_access_required")

    with open_read_scope(db, workspace_id):
        PostgresMessages(PostgresUnitOfWork(None)).stage_notice("routing-test", notice, trigger_id=trigger_id)

    query = select(EventRecord).where(EventRecord.network_id == workspace_id)
    db.commit()

    with Session(engine) as reader:
        row, = reader.scalars(query)
        assert (row.source, row.target) == ("system:workspace", "channel/routing-test")
        assert "agent-private" in row.payload["content"]
        assert row.metadata_["system_notice"] == "agent_access_required"
    assert row.metadata_["target_agents"] == ["__no_response__"]
