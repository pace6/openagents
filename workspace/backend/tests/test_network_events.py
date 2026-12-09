import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.business.network_events import NetworkEvent, NetworkEventPage, OpaqueEventEnvelope, PersonPresence
from app.business.room_messages import RoomFollowUps
from app.infrastructure.postgres.conversations import _scope_state, open_read_scope
from app.infrastructure.postgres.network_events import stage_agent_command
from app.infrastructure.postgres.room_messages import PostgresRoomPosting
from app.models import EventRecord, Workspace
from app.business.network_events import agent_work_stopped
from app.infrastructure.postgres.stop_history import PostgresStopHistory
from app.services.event_store import EventStore, Service


CONTROL = "workspace.agent.control"


@pytest.fixture
def no_network_boundary(monkeypatch):
    calls = []

    def reject(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("Internal command work crossed the network Boundary")

    monkeypatch.setattr("app.boundary.network_events._open_scope", reject)
    yield
    assert calls == []


def post(client, workspace, kind=CONTROL, *, target="openagents:agent-alpha", **fields):
    return client.post("/v1/events", headers={"X-Workspace-Token": workspace["token"]}, json={
        "network": workspace["id"], "type": kind, "source": "human:someone",
        "target": target, **fields,
    })


def test_raw_control_with_session_revoked_metadata_rolls_back(client, workspace, db, monkeypatch):
    published = []
    monkeypatch.setattr("app.routers.events.publish_event_snapshot", lambda *args: published.append(args))
    response = post(client, workspace, metadata={"session_error": "session_revoked"})

    assert response.status_code == 401
    assert "session_revoked" in response.json()["message"]
    assert db.scalar(select(EventRecord).where(EventRecord.type == CONTROL)) is None
    assert published == []


def test_generic_poll_keeps_mixed_rows_and_targets(client, workspace):
    first = post(client, workspace, "external.example.ready", payload={"version": 3}).json()["data"]
    second = post(client, workspace, payload={"action": "future-command"}, visibility="direct").json()["data"]
    post(client, workspace, target="openagents:another-agent", payload={"action": "stop"})
    response = client.get("/v1/events", headers={"X-Workspace-Token": workspace["token"]},
                          params={"network": workspace["id"], "target": "openagents:agent-alpha"})
    page = response.json()["data"]

    assert response.status_code == 200
    assert {row["id"]: row for row in page["events"]} == {
        first["id"]: {**first, "visibility": "channel"},
        second["id"]: {**second, "visibility": "direct"},
    }
    assert page["oldest_id"] == page["events"][0]["id"]
    assert page["newest_id"] == page["events"][-1]["id"]
    assert page["has_more"] is False
    assert "next_cursor" not in page


@pytest.mark.parametrize(("action", "entry", "method", "workspace_wide"), [
    ("stop", "_room_work", "stop_agent_work", False),
    ("set_mode", "_workspace_events", "submit_agent_command", False),
    ("stop", "_room_work", "stop_agent_work", True),
])
def test_raw_control_boundary_dispatches_to_the_bound_port(
        client, workspace, monkeypatch, action, entry, method, workspace_wide):
    seen = []
    published = []

    def receive(command):
        seen.append(command)
        return command

    def publish(network, snapshot):
        assert len(seen) == 1
        published.append((network, snapshot))

    monkeypatch.setattr(f"app.boundary.network_events.{entry}", SimpleNamespace(**{method: receive}))
    monkeypatch.setattr("app.routers.events.publish_event_snapshot", publish)
    if workspace_wide:
        target, visibility = "core", "channel"
        payload = {"action": action}
        response = post(client, workspace, target=target, payload=payload, metadata={"opaque": 1})
    else:
        target, visibility = "openagents:agent-alpha", "direct"
        payload = {"action": action, "channel": "topic"}
        response = post(client, workspace, payload=payload, visibility=visibility)

    assert response.status_code == 200
    command, = seen
    assert command.network_id == workspace["id"]
    assert (command.target, command.visibility) == (target, visibility)
    assert command.payload == payload
    receipt = response.json()["data"]
    assert receipt["id"] == command.id
    if workspace_wide:
        assert receipt == {
            "id": command.id, "type": CONTROL, "source": "human:someone", "target": "core",
            "payload": {"action": "stop"}, "metadata": {"opaque": 1}, "timestamp": command.timestamp,
        }
        assert published == [(workspace["id"], {**receipt, "visibility": "channel"})]


def test_generic_poll_boundary_translates_to_the_workspace_port(client, workspace, monkeypatch):
    seen = []

    def receive(query):
        seen.append(query)
        return NetworkEventPage([], None, None, False, False, None, None)

    monkeypatch.setattr("app.boundary.network_events._workspace_events",
                        SimpleNamespace(poll_network_events=receive))
    response = client.get("/v1/events", headers={"X-Workspace-Token": workspace["token"]}, params={
        "network": workspace["id"], "target": "openagents:agent-alpha", "type": CONTROL,
        "after": "cursor", "sort": "desc", "limit": 10,
    })
    assert response.status_code == 200
    assert response.json()["data"] == {"events": [], "has_more": False, "oldest_id": None, "newest_id": None}
    assert len(seen) == 1
    query = seen[0]
    assert (query.target, query.event_type, query.after, query.sort, query.limit) == (
        "openagents:agent-alpha", CONTROL, "cursor", "desc", 10,
    )


@pytest.mark.parametrize("kind", ["workspace.user.joined", "workspace.user.heartbeat", "workspace.user.left"])
def test_raw_presence_boundary_passes_the_browser_wire_to_the_presence_operation(client, workspace, monkeypatch, kind):
    seen = []

    def record(presence):
        seen.append(presence)
        return presence

    monkeypatch.setattr("app.boundary.network_events._workspace_events", SimpleNamespace(record_person_presence=record))
    payload = {"user_id": "browser", "user_name": "Browser guest"}
    response = post(client, workspace, kind, target="core", visibility="network", payload=payload)

    assert response.status_code == 200
    saved, = seen
    assert isinstance(saved, PersonPresence)
    assert (saved.type, saved.source, saved.target, saved.visibility, saved.payload) == (
        kind, "human:someone", "core", "network", payload,
    )
    assert response.json()["data"]["id"] == saved.id


def test_raw_opaque_boundary_keeps_sender_separate_from_the_opaque_envelope(client, workspace, monkeypatch):
    seen = []

    def record(sender, envelope):
        seen.append((sender, envelope))
        return NetworkEvent(envelope.id, envelope.network_id, envelope.type, sender, envelope.target,
                            123, envelope.payload, envelope.metadata, envelope.visibility)

    monkeypatch.setattr("app.boundary.network_events._workspace_events", SimpleNamespace(record_network_event=record))
    response = post(client, workspace, "vendor.custom", target="core", payload={"value": 7}, metadata={"extra": 8})

    assert response.status_code == 200
    (sender, envelope), = seen
    assert sender == "human:someone"
    assert isinstance(envelope, OpaqueEventEnvelope)
    assert (envelope.type, envelope.target, envelope.payload, envelope.metadata) == (
        "vendor.custom", "core", {"value": 7}, {"extra": 8},
    )
    assert response.json()["data"]["timestamp"] == 123


@pytest.mark.parametrize("commit", [True, False])
@pytest.mark.parametrize(("action", "payload"), [
    ("model.set", {"model": "next"}),
    ("skill.install", {"skill": "review"}),
    ("skill.uninstall", {"skill": "review"}),
    ("relocate", {"relocation_id": "move"}),
])
def test_direct_command_snapshot_follows_the_parent_transaction(
        db, workspace, monkeypatch, no_network_boundary, commit, action, payload):
    seen = []

    def publish(topic, payload):
        if topic == f"ws:{workspace['id']}:events":
            snapshot = json.loads(payload)
            with Session(db.get_bind()) as reader:
                row = reader.get(EventRecord, snapshot["id"])
                model = reader.get(Workspace, workspace["id"]).name
            seen.append((snapshot, row is not None, model))

    monkeypatch.setattr("app.cache.publish_event", publish)
    ws = db.get(Workspace, workspace["id"])
    ws.name = "Parent value"
    stage_agent_command(db, ws, "agent-alpha", action, payload)
    assert seen == []
    staged = db.scalar(select(EventRecord).where(EventRecord.type == CONTROL))
    assert (staged.visibility, staged.payload) == ("direct", {"action": action, **payload})
    if not commit:
        db.rollback()
        assert seen == []
        assert db.scalar(select(EventRecord).where(EventRecord.type == CONTROL)) is None
        return

    db.commit()
    assert len(seen) == 1
    snapshot, saved, model = seen[0]
    assert saved
    assert model == "Parent value"
    assert snapshot == {
        "id": snapshot["id"], "timestamp": snapshot["timestamp"],
        "type": CONTROL, "source": "human:system", "target": "openagents:agent-alpha",
        "payload": {"action": action, **payload}, "metadata": {},
    }


@pytest.mark.parametrize(("scope", "timestamp", "stopped"), [
    (None, 11, True), ("room", 11, True), ("elsewhere", 11, False), (None, 10, False),
])
def test_stop_uses_a_strictly_newer_room_or_workspace_command(
        db, workspace, no_network_boundary, scope, timestamp, stopped):
    db.add_all([
        EventRecord(id="human", network_id=workspace["id"], type="workspace.message.posted",
                    source="human:someone", target="channel/room", timestamp=10),
        EventRecord(id="stop", network_id=workspace["id"], type=CONTROL, source="human:system",
                    target="openagents:agent-alpha", timestamp=timestamp,
                    payload={"action": "stop", **({"channel": scope} if scope else {})}),
    ])
    db.commit()

    history = PostgresStopHistory(EventStore(db, workspace["id"], Service()))
    assert agent_work_stopped(history, "room") is stopped


def test_room_routing_reads_stop_history_from_its_current_store(
        db, workspace, monkeypatch, no_network_boundary):
    with open_read_scope(db, workspace["id"]):
        store = _scope_state.get().store
        reads = []

        def latest_timestamp(current_store, *args):
            reads.append(("human", current_store is store))
            return 10

        def read_events(current_store, *args):
            reads.append(("commands", current_store is store))
            return [{"action": "stop", "channel": "room"}]

        monkeypatch.setattr(type(store), "latest_timestamp", latest_timestamp)
        monkeypatch.setattr(type(store), "read_events", read_events)
        posting = PostgresRoomPosting(Mock(spec=RoomFollowUps), object(), object(), Mock(), object())
        assert posting.stopped(SimpleNamespace(name="room")) is True
        assert reads == [("human", True), ("commands", True)]
