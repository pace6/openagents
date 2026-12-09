"""Watch, Routine and Timer behavior at v79, through their production entries."""

import json
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    AgentWatch, Channel, ChannelMember, EventRecord, Node,
    RoutineRecord, WorkspaceMember,
)
from app.services import agent_stream, event_delivery, router_model
from tests.characterization_helpers import (
    machine, saved, sign_in,  # noqa: F401
)
from tests.scheduler_helpers import (
    committed_messages, delivery, make_due, new_routine, new_watch, poll_agent, post, room, route, run_due_pass,
)


def test_http_reply_delivers_the_committed_wake_for_a_watched_agent(client, db, workspace, delivery, monkeypatch):
    """Smoke: Watches.record_fire, WatchMessages.stage and WatchDelivery.publish/dispatch on the HTTP path."""
    for name in ("origin", "work"):
        room(db, workspace, name)
    watching = saved(new_watch(client, workspace, subject_kind="agent", subject="agent-alpha"))["watch"]
    invalidated = []
    delete_key = event_delivery.cache.delete_key
    wake_channel = agent_stream.wake_channel(workspace["id"])

    def record_delete(key):
        committed_wakes = sum(scope == wake_channel and data.get("m") == ["system:watch"]
                              for scope, data in delivery.events)
        invalidated.append((committed_wakes, key))
        delete_key(key)

    visible_at_publication = {}
    publish = event_delivery.cache.publish_event

    def record_publish(channel, payload):
        event = json.loads(payload)
        if channel == f"ws:{workspace['id']}:events" and event.get("source") == "system:watch":
            with Session(db.get_bind()) as reader:
                visible_at_publication[event["id"]] = reader.get(EventRecord, event["id"]) is not None
        publish(channel, payload)

    monkeypatch.setattr(event_delivery.cache, "publish_event", record_publish)
    monkeypatch.setattr(event_delivery.cache, "delete_key", record_delete)
    keys = {key for pair in event_delivery.poll_cache_keys_for(workspace["id"], "workspace.message.posted")
            for key in pair}
    sent = post(client, workspace, metadata={"cloud_agent_depth": 1}, status_kind="success")
    wake, = committed_messages(db, workspace, "system:watch")
    assert wake.target == "channel/origin"
    assert wake.metadata_["watch"]["ids"] == [watching["id"]]
    assert wake.metadata_["watch"]["source_event_id"] == sent["id"]
    assert wake.metadata_["target_agents"] == ["watcher"]
    assert wake.metadata_["cloud_agent_depth"] == 2
    assert wake.metadata_["watch"]["kind"] == "completed"
    publications = [data for scope, data in delivery.events
                    if scope == f"ws:{workspace['id']}:events" and data.get("source") == "system:watch"]
    assert [data["id"] for data in publications] == [wake.id]
    assert visible_at_publication == {wake.id: True}
    assert keys and keys <= {key for count, key in invalidated if count == 1}
    with Session(db.get_bind()) as reader:
        stored = reader.get(AgentWatch, watching["id"])
        assert (stored.subject_kind, stored.subject, stored.fires) == ("agent", "agent-alpha", 1)
    assert sum(item["source"] == "system:watch" for item in delivery.invocations) == 1
    assert all(item["source"] != "system:watch" for item in delivery.pushes)
    assert not any(item.get("source") == "system:watch" for item in delivery.notifications)


def test_sharing_persists_the_persons_kickoff_without_waking_the_watch(
    client, db, workspace, sign_in, delivery,
):
    """Cross-module smoke for the Sharing kickoff and WatchFollowUp.wake_watchers; waits for Sharing.

    The kickoff has a human source, so it never becomes a watch reply candidate.
    """
    who = sign_in(workspace, "requester")
    room(db, workspace, "origin")
    watch = saved(new_watch(client, workspace, subject_kind="agent", subject="agent-alpha"))["watch"]
    request = saved(client.post("/v1/agents/agent-alpha/requests", headers=who,
                                json={"network": workspace["id"], "content": "Inspect the queue"}))
    kickoff = [row for row in committed_messages(db, workspace, "human:Requester")
               if row.target == f"channel/{request['channel']}"]
    assert len(kickoff) == 1
    assert [entry["id"] for entry in delivery.invocations] == [kickoff[0].id]
    with Session(db.get_bind()) as reader:
        assert reader.get(AgentWatch, watch["id"]).fires == 0
    assert committed_messages(db, workspace, "system:watch") == []


def test_routine_scheduler_post_history_and_targeted_poll(client, db, workspace, delivery):
    """Smoke: Routines.claim_due, RoutineScheduling.fire_routine, ScheduledWorkspace.stage and Routines.runs preserve committed poll and history."""
    room(db, workspace, "origin")
    db.add_all([
        WorkspaceMember(workspace_id=workspace["id"], agent_name="other", agent_type="claude"),
        Node(workspace_id=workspace["id"], node_key="target-device", token="target-device-token"),
        Node(workspace_id=workspace["id"], node_key="other-device", token="other-device-token"),
    ])
    db.commit()
    routine = saved(new_routine(client, workspace, source_channel="origin"))
    make_due(db, RoutineRecord, routine["id"], "next_fires_at")
    run_due_pass()

    fired, = committed_messages(db, workspace, "system:routine")
    assert fired.target == "channel/routines:agent-alpha"
    assert fired.visibility == "channel"
    assert fired.payload["routine_id"] == routine["id"]
    assert fired.payload["routine_agent"] == "agent-alpha"
    assert fired.payload["source_channel"] == "origin"
    assert fired.payload["content"].startswith(
        '**Routine Context for "Queue check"**\n\nUse the saved instructions.\n\n---\n\n'
        'Routine "Queue check" fired: Inspect the queue'
    )
    assert "Source conversation: origin." in fired.payload["content"]
    assert fired.metadata_["target_agents"] == ["agent-alpha"]
    assert not delivery.invocations and not delivery.pushes
    assert any(scope == agent_stream.wake_channel(workspace["id"]) and data["m"] == ["system:routine"]
               for scope, data in delivery.events)
    assert not any(scope == f"ws:{workspace['id']}:events" for scope, _ in delivery.events)
    with Session(db.get_bind()) as reader:
        assert reader.scalar(select(EventRecord.id).where(EventRecord.target == "channel/origin")) is None
        assert reader.get(RoutineRecord, routine["id"]).last_fired_at is not None

    assert [row["id"] for row in poll_agent(client, workspace, "agent-alpha", "target-device-token")] == [fired.id]
    assert poll_agent(client, workspace, "other", "other-device-token") == []
    history_url = route(workspace, f"routines/{routine['id']}/runs")
    assert saved(client.get(history_url, headers=machine(workspace)))["runs"] == [{
        "id": fired.id, "started_at": fired.timestamp, "status": "waiting", "summary": None,
        "channel_name": "routines:agent-alpha",
    }]


def test_http_run_now_is_claimed_by_the_real_tick_and_delivered_to_the_agent_inbox(client, db, workspace, delivery):
    """Smoke: Routines.lock_for_run, Routines.save, Routines.claim_due and ScheduledWorkspace.stage join the request and the tick."""
    db.add(Node(workspace_id=workspace["id"], node_key="run-now-device", token="run-now-token"))
    db.commit()
    routine = saved(new_routine(client, workspace))
    assert saved(client.post(route(workspace, f"routines/{routine['id']}/run"), headers=machine(workspace))) == {
        "status": "queued",
    }
    assert poll_agent(client, workspace, "agent-alpha", "run-now-token") == []

    run_due_pass()

    fire, = poll_agent(client, workspace, "agent-alpha", "run-now-token")
    assert (fire["source"], fire["target"], fire["payload"]["routine_id"]) == (
        "system:routine", "channel/routines:agent-alpha", routine["id"],
    )


@pytest.fixture
def reassignment(client, db, workspace, monkeypatch, delivery):
    routine = saved(new_routine(client, workspace))
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="alternate", agent_type="claude"))
    db.commit()
    context = SimpleNamespace(called=Event(), release=Event())
    context.release.set()

    def generate(**_):
        context.called.set()
        assert context.release.wait(5)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="New instructions"))])

    monkeypatch.setattr(router_model, "get_router_api_key", lambda: "test-key")
    monkeypatch.setattr(router_model, "get_llm_client",
                        lambda: (SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=generate))), "openai"))

    def edit(**changes):
        request = TestClient(client.app, raise_server_exceptions=False)
        return request.patch(f"/v1/routines/{routine['id']}", headers=machine(workspace), json={
            "network": workspace["id"], "source": "alternate", "message": "Check the report again",
            **changes,
        })

    return routine["id"], edit, context


def queue_members(reader, workspace, name):
    return set(reader.scalars(select(ChannelMember.agent_name).join(Channel).where(
        Channel.workspace_id == workspace["id"], Channel.name == name,
    )))


def test_reassignment_persists_the_new_agreement_atomically(client, engine, workspace, reassignment):
    """Smoke: editing the agent keeps the agreement and creates its new queue."""
    routine_id, edit, context = reassignment
    with Session(engine) as reader:
        old_members = queue_members(reader, workspace, "routines:agent-alpha")
    assert old_members == {"agent-alpha"}

    assert saved(edit())["id"] == routine_id
    assert context.called.is_set()

    with Session(engine) as reader:
        row = reader.get(RoutineRecord, routine_id)
        queue = reader.scalar(select(Channel).where(Channel.workspace_id == workspace["id"],
                                                     Channel.name == "routines:alternate"))
        assert queue_members(reader, workspace, "routines:agent-alpha") == old_members
        assert (row.created_by, row.channel_name, row.message, row.context) == (
            "alternate", "routines:alternate", "Check the report again", "New instructions",
        )
        assert queue is not None
        assert queue_members(reader, workspace, "routines:alternate") == {"alternate"}
