"""Room recipient choices whose inbox read uses PostgreSQL's JSONB containment."""

from sqlalchemy.orm import Session

from app.models import Channel, EventRecord
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.postgres_helpers import worker_pg  # noqa: F401
from tests.test_room_routing_characterization import POSTED, _post, routing_room  # noqa: F401


def test_room_http_keeps_missing_targets_distinct_from_no_response_but_poll_excludes_both(
    db, worker_pg, routing_room, client,
):
    """characterization; split in P2–P4"""
    workspace_id, room_id, target, auth = routing_room
    db.get(Channel, room_id).response_mode = "passive"
    db.commit()

    absent = saved(_post(client, workspace_id, "channel/missing", auth, "Ordinary chat"))
    quiet = saved(_post(client, workspace_id, target, auth, "Ordinary chat"))
    addressed = saved(_post(client, workspace_id, target, auth, "Please ask @alpha"))

    with Session(worker_pg) as reader:
        assert "target_agents" not in reader.get(EventRecord, absent["id"]).metadata_
        assert reader.get(EventRecord, quiet["id"]).metadata_["target_agents"] == ["__no_response__"]
    inbox = saved(client.get("/v1/events", headers={"X-Workspace-Token": "routing-parity-token"}, params={
        "network": workspace_id, "type": POSTED, "target_agents": "alpha",
    }))["events"]
    assert [event["id"] for event in inbox] == [addressed["id"]]
