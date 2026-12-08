"""PostgreSQL coverage for Workspace message targets and inboxes."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.boundary.conversations import conversation_reads
from app.models import DmPairSummary, EventRecord
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_conversation_operations import inbox_poll
from tests.test_dm_pair_summary_postgres import install_trigger
from tests.test_raw_event_compatibility import post
from tests.test_scheduler_boundaries import seed_workspace


def test_raw_direct_post_to_core_cannot_create_a_bare_pair(client, db, pg):
    """End-to-end smoke for RoomMessageStore.append and the DM summary trigger."""
    workspace = seed_workspace(db, "message-target")
    install_trigger(pg)

    response = post(client, workspace, {
        "type": "workspace.message.posted", "source": "human:user",
        "target": "core", "visibility": "direct", "payload": {"content": "Hello"},
    })

    assert response.status_code == 422
    assert response.json() == {
        "code": 422,
        "message": "target must be a room (channel/…), a person (human:…) or a bot (openagents:…)",
        "data": None,
    }
    with Session(pg) as saved:
        assert saved.scalar(select(EventRecord.id).where(
            EventRecord.network_id == workspace["id"], EventRecord.type == "workspace.message.posted",
        )) is None
        assert saved.scalar(select(DmPairSummary.agent_a).where(
            DmPairSummary.workspace_id == workspace["id"],
        )) is None


def test_inbox_after_excludes_stored_untargeted_human_messages(db):
    """Inbox.after filters the PostgreSQL JSONB recipient array."""
    workspace = seed_workspace(db, "message-inbox")
    for seq, (event_id, target, metadata) in enumerate([
        ("untargeted", "core", {}),
        ("empty-recipients", "channel/general", {"target_agents": []}),
        ("alpha-message", "channel/general", {"target_agents": ["alpha"]}),
        ("beta-message", "channel/general", {"target_agents": ["beta"], "quoted_bot": "alpha"}),
    ], start=1):
        db.add(EventRecord(id=event_id, network_id=workspace["id"], type="workspace.message.posted",
                           source="human:user", target=target, timestamp=seq,
                           payload={"content": event_id}, metadata_=metadata))
    db.commit()

    with conversation_reads(db, workspace["id"], head=lambda: None) as reads:
        assert [row.id for row in reads.take_inbox("alpha", inbox_poll(None)).rows] == ["alpha-message"]
        assert [row.id for row in reads.take_inbox("beta", inbox_poll(None)).rows] == ["beta-message"]
