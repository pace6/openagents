"""Watch, Routine and Timer behavior at v79, through their production entries."""

import asyncio
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import config
from app.models import (
    AgentWatch, Channel, ChannelHumanMember, ChannelMember, CloudAgentConfig, EventRecord, Node,
    RoutineRecord, TimerRecord, WorkspaceMember,
)
from app.services import agent_stream, bot_issues, event_delivery
from app.services.access_model import create_grant
from app.services.yumi import WorkspaceApi, execute_tool
from tests.characterization_helpers import (
    join_share_guest, machine, published_share, saved, share_token, sign_in,  # noqa: F401
)
from tests.scheduler_helpers import (
    committed_messages, delivery, make_due, new_routine, new_timer, new_watch, poll_agent, post, room, route, run_due_pass,
)


def refusal(response, status, message):
    assert response.status_code == status, response.text
    assert response.json() == {"code": status, "message": message, "data": None}


def test_yumi_watch_tools_use_the_acting_person_and_stored_watch(client, db, workspace, sign_in):
    """Cross-module smoke for signed Yumi tool attribution through WatchAccess.room and Watches.save, list_active and set_status; waits for Yumi."""
    sign_in(workspace, "person")
    room(db, workspace, "origin", visibility="private", owner="person@issue.test")
    room(db, workspace, "work")

    async def exercise():
        unauthenticated = await execute_tool(WorkspaceApi(workspace["id"]), "yumi", "watch_thread",
                                             {"thread": "work"}, channel_name="origin")
        assert unauthenticated["ok"] is False
        api = WorkspaceApi(workspace["id"], "person@issue.test")
        watch = await execute_tool(api, "yumi", "watch_thread", {"thread": "work", "note": "Tell me"},
                                   channel_name="origin")
        assert watch["ok"], watch
        listed = await execute_tool(api, "yumi", "list_watches", {})
        assert [row["watch_id"] for row in listed["watches"]] == [watch["watch_id"]]
        assert (await execute_tool(api, "yumi", "stop_watch", {"watch_id": watch["watch_id"]}))["ok"]
        return watch["watch_id"]

    watch_id = asyncio.run(exercise())
    with Session(db.get_bind()) as reader:
        row = reader.get(AgentWatch, watch_id)
        assert (row.status, row.watcher_agent, row.origin_channel) == ("stopped", "yumi", "origin")


def test_http_and_hosted_replies_coalesce_two_groups_without_pushing_the_wakes(
    client, db, workspace, delivery, drain_workspace_executors, monkeypatch, sign_in,
):
    """Smoke: Watches.record_fire, WatchMessages.stage, WatchWork.commit and WatchDelivery.publish/dispatch keep HTTP and hosted follow-up in commit order."""
    for name in ("origin", "second-origin", "work"):
        room(db, workspace, name)
    one = saved(new_watch(client, workspace, note="First note", max_fires=1))["watch"]
    two = saved(new_watch(client, workspace, subject_kind="agent", subject="agent-alpha",
                          note="Second note"))["watch"]
    three = saved(new_watch(client, workspace, channel="second-origin", source="openagents:second"))["watch"]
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
    wakes = committed_messages(db, workspace, "system:watch")
    assert len(wakes) == 2
    by_target = {wake.target: wake for wake in wakes}
    first = by_target["channel/origin"]
    assert set(first.metadata_["watch"]["ids"]) == {one["id"], two["id"]}
    assert first.metadata_["watch"]["source_event_id"] == sent["id"]
    assert first.metadata_["target_agents"] == ["watcher"]
    assert first.metadata_["cloud_agent_depth"] == 2
    assert first.metadata_["watch"]["kind"] == "completed"
    assert "First note" in first.payload["content"] and "Second note" in first.payload["content"]
    assert by_target["channel/second-origin"].metadata_["watch"]["ids"] == [three["id"]]
    publications = [data for scope, data in delivery.events
                    if scope == f"ws:{workspace['id']}:events" and data.get("source") == "system:watch"]
    assert {data["id"] for data in publications} == {wake.id for wake in wakes}
    assert visible_at_publication == {wake.id: True for wake in wakes}
    assert keys
    for committed_wakes in (1, 2):
        assert keys <= {key for count, key in invalidated if count == committed_wakes}
    with Session(db.get_bind()) as reader:
        assert (reader.get(AgentWatch, one["id"]).fires, reader.get(AgentWatch, one["id"]).status) == (1, "exhausted")
        assert reader.get(AgentWatch, two["id"]).fires == 1
        assert reader.get(AgentWatch, three["id"]).fires == 1

    sign_in(workspace, "hosted-asker")
    cfg = CloudAgentConfig(workspace_id=workspace["id"], agent_name="agent-alpha", provider="openagents",
                           model="test", api_key="")
    db.add(cfg)
    db.commit()
    token = bot_issues.run_reference(cfg, "channel/work", "human:hosted-asker@issue.test", depth=1)
    answer = client.post("/v1/mcp/bot", headers={"Authorization": f"Bearer {token}"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "workspace_post_reply", "arguments": {"text": "Hosted answer"}},
    })
    assert answer.status_code == 200
    assert answer.json()["result"]["isError"] is False
    drain_workspace_executors()
    wakes = committed_messages(db, workspace, "system:watch")
    hosted = [wake for wake in wakes if "Hosted answer" in wake.payload["content"]]
    assert {wake.target for wake in hosted} == {"channel/origin", "channel/second-origin"}
    assert all(wake.metadata_["watch"]["kind"] == "completed" for wake in hosted)
    assert len([entry for entry in delivery.invocations if entry["source"] == "system:watch"]) == 4
    assert visible_at_publication == {wake.id: True for wake in wakes}
    assert all(entry["source"] != "system:watch" for entry in delivery.pushes)
    assert not any(entry.get("source") == "system:watch" for entry in delivery.notifications)


def test_watch_rechecks_private_membership_and_refuses_an_empty_nonpersonal_origin(client, db, workspace, delivery):
    """Cross-module smoke for WatchAccess.readers, RelaySource.readable_by and WatchMessages.stage with Access membership changes; waits for Access."""
    owner = "owner@example.test"
    room(db, workspace, "work", visibility="private", owner=owner)
    room(db, workspace, "origin", visibility="private", owner=owner)
    room(db, workspace, "empty", visibility="private")
    source = db.scalar(select(Channel).where(Channel.name == "work"))
    origin = db.scalar(select(Channel).where(Channel.name == "origin"))
    db.add(ChannelMember(channel_id=source.id, agent_name="agent-alpha"))
    db.commit()
    allowed = saved(new_watch(client, workspace))["watch"]
    empty = saved(new_watch(client, workspace, channel="empty"))["watch"]
    post(client, workspace, content="Initial answer")
    db.add(ChannelHumanMember(channel_id=origin.id, user_email="new-reader@example.test"))
    db.commit()
    post(client, workspace, content="Answer after audience changed")
    wake, = committed_messages(db, workspace, "system:watch")
    assert wake.target == "channel/origin"
    assert "Initial answer" in wake.payload["content"]
    with Session(db.get_bind()) as reader:
        assert reader.get(AgentWatch, allowed["id"]).fires == 1
        assert reader.get(AgentWatch, empty["id"]).fires == 0


def test_watch_rechecks_actual_room_readers_and_skips_guest_same_room_and_wake_depth(
    client, db, workspace, delivery, monkeypatch,
):
    """Cross-module smoke for WatchAccess.readers, RelaySource.readable_by and WatchDelivery.dispatch with Access and hosted depth checks."""
    for name in ("origin", "same-reader", "other-reader", "secret"):
        room(db, workspace, name, visibility="public" if name == "origin" else "private",
             owner="outsider@example.test" if name == "other-reader" else "owner@example.test")
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="guest-bot",
                           owner_email="guest@guest.invalid", agent_type="claude"))
    secret = db.scalar(select(Channel).where(Channel.name == "secret"))
    db.add_all([ChannelMember(channel_id=secret.id, agent_name=name) for name in ("agent-alpha", "guest-bot")])
    db.commit()
    for origin in ("same-reader", "other-reader", "origin", "secret"):
        saved(new_watch(client, workspace, channel=origin, subject_kind="agent", subject="agent-alpha"))
    saved(new_watch(client, workspace, channel="origin", subject_kind="agent", subject="guest-bot"))
    monkeypatch.setattr(config, "CLOUD_AGENT_MAX_DEPTH", 3)
    post(client, workspace, channel="secret", metadata={"cloud_agent_depth": 2})
    post(client, workspace, channel="secret", source="openagents:guest-bot")
    wakes = committed_messages(db, workspace, "system:watch")
    assert [(wake.target, wake.metadata_["cloud_agent_depth"]) for wake in wakes] == [("channel/same-reader", 3)]
    assert [entry[0] for entry in delivery.targets].count("system:watch") == 0
    assert [entry["source"] for entry in delivery.invocations].count("system:watch") == 1


def test_watch_ignores_attachment_only_posts_and_direct_replies(client, db, workspace, delivery):
    """Cross-module smoke for room and direct message ingress into WatchFollowUp.wake_watchers, preserving stored attachments and visibility."""
    room(db, workspace, "origin")
    room(db, workspace, "work")
    watch = saved(new_watch(client, workspace, subject_kind="agent", subject="agent-alpha"))["watch"]
    attached = post(client, workspace, content="", attachments=[{"name": "notes.txt", "url": "https://example.test/notes.txt"}])
    direct = post(client, workspace, target="human:test@example.com", visibility="direct", content="Direct answer")
    with Session(db.get_bind()) as reader:
        assert reader.get(EventRecord, attached["id"]).payload.get("attachments")
        assert reader.get(EventRecord, direct["id"]).visibility == "direct"
        assert reader.get(AgentWatch, watch["id"]).fires == 0
    assert committed_messages(db, workspace, "system:watch") == []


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


def test_routine_private_source_has_public_queue_and_full_readback_but_guest_projection_is_reduced(
    client, db, workspace, sign_in, delivery,
):
    """Cross-module smoke for Rooms.create, Routines.save and for_source_room with signed Access and guest resources; waits for Sharing."""
    viewer = sign_in(workspace, "observer", "viewer")
    room(db, workspace, "private-source", visibility="private", owner="creator@example.test")
    routine = saved(new_routine(client, workspace, headers=viewer, source_channel="private-source"))
    with Session(db.get_bind()) as reader:
        queue = reader.scalar(select(Channel).where(Channel.workspace_id == workspace["id"],
                                                    Channel.name == "routines:agent-alpha"))
        assert (queue.title, queue.master_agent, queue.visibility) == ("agent-alpha", "agent-alpha", "public")
        assert reader.get(ChannelMember, (queue.id, "agent-alpha")) is not None
        assert reader.get(RoutineRecord, routine["id"]).source_channel_name == "private-source"
    full = saved(client.get(route(workspace, "routines"), headers=viewer))["routines"]
    assert [(row["source_channel_name"], row["context"]) for row in full] == [
        ("private-source", "Use the saved instructions.")
    ]
    assert full[0]["latest_run"] is None
    assert saved(client.delete(f"/v1/routines/{routine['id']}?network=ignored", headers=viewer)) == {
        "id": routine["id"], "status": "cancelled"
    }
    with Session(db.get_bind()) as reader:
        assert reader.get(RoutineRecord, routine["id"]).status == "cancelled"
        assert reader.get(Channel, queue.id) is not None

    refusal(client.delete(route(workspace, f"routines/{routine['id']}"), headers=viewer),
            400, "Routine is already cancelled")
    refusal(client.get(f"/v1/routines/{routine['id']}/runs?network=missing", headers=viewer),
            401, "Invalid credentials")
    share = published_share(client)
    share_workspace = {"id": share["workspaceId"], "token": share["token"]}
    origin = share["channel"]["name"]
    visitor = join_share_guest(client, share_token(share))
    guest_headers = {"X-Guest-Session": visitor["session"]}
    for kind in ("routines", "watches", "timers"):
        refusal(client.get(route(share_workspace, kind), headers=guest_headers), 401, "Invalid credentials")
    linked = saved(new_routine(client, share_workspace, source="pr-reviewer", source_channel=origin))
    saved(new_routine(client, share_workspace, source="pr-reviewer", name="Unlinked"))
    full_share = saved(client.get(route(share_workspace, "routines"), headers=machine(share_workspace)))["routines"]
    projected = saved(client.get(f"/v1/guest-links/public/{share_token(share)}/resources"))["routines"]
    assert {row["name"] for row in full_share} == {"Queue check", "Unlinked"}
    assert [item["id"] for item in projected] == [linked["id"]]
    assert projected[0]["name"] == linked["name"]
    assert set(projected[0]).isdisjoint({"message", "context", "source_channel_name", "channel_name", "latest_run"})


@pytest.mark.parametrize("fields", [
    {"status": "active"}, {"context": "Use the saved instructions."}, {"source_channel": "origin"}, {},
], ids=["status", "context", "source-room", "empty"])
def test_routine_patch_repeating_a_supplied_field_publishes_the_refresh_hint(client, db, workspace, delivery, fields):
    """Smoke: Routines.save and the shared UnitOfWork.commit propagate a refresh only for a supplied field."""
    room(db, workspace, "origin")
    routine = saved(new_routine(client, workspace, channel="origin"))
    delivery.events.clear()

    updated = saved(client.patch(f"/v1/routines/{routine['id']}", headers=machine(workspace),
                                 json={"network": workspace["id"], **fields}))

    assert updated == routine
    hints = [payload for channel, payload in delivery.events if channel == agent_stream.ui_wake_channel(workspace["id"])]
    assert hints == ([{"topics": ["routines"]}] if fields else [])


@pytest.mark.parametrize("linked", [False, True])
def test_routine_scheduler_post_history_and_targeted_poll(client, db, workspace, delivery, linked):
    """Smoke: Routines.claim_due, RoutineScheduling.fire_routine, ScheduledWorkspace.stage and Routines.runs preserve committed poll and history."""
    room(db, workspace, "origin")
    db.add_all([
        WorkspaceMember(workspace_id=workspace["id"], agent_name="other", agent_type="claude"),
        Node(workspace_id=workspace["id"], node_key="target-device", token="target-device-token"),
        Node(workspace_id=workspace["id"], node_key="other-device", token="other-device-token"),
    ])
    db.commit()
    routine = saved(new_routine(client, workspace, source_channel="origin" if linked else None))
    make_due(db, RoutineRecord, routine["id"], "next_fires_at")
    run_due_pass()

    fired, = committed_messages(db, workspace, "system:routine")
    assert fired.target == "channel/routines:agent-alpha"
    assert fired.visibility == "channel"
    assert fired.payload["routine_id"] == routine["id"]
    assert fired.payload["routine_agent"] == "agent-alpha"
    assert fired.payload["source_channel"] == ("origin" if linked else None)
    assert fired.payload["content"].startswith(
        '**Routine Context for "Queue check"**\n\nUse the saved instructions.\n\n---\n\n'
        'Routine "Queue check" fired: Inspect the queue'
    )
    assert ("Source conversation: origin." in fired.payload["content"]) == linked
    assert fired.metadata_["target_agents"] == ["agent-alpha"]
    assert not delivery.invocations and not delivery.pushes
    assert any(scope == agent_stream.wake_channel(workspace["id"]) and data["m"] == ["system:routine"]
               for scope, data in delivery.events)
    assert not any(scope == f"ws:{workspace['id']}:events" for scope, _ in delivery.events)
    with Session(db.get_bind()) as reader:
        assert reader.scalar(select(EventRecord.id).where(EventRecord.target == "channel/origin")) is None
        first_stamp = reader.get(RoutineRecord, routine["id"]).last_fired_at
        assert first_stamp is not None

    assert [row["id"] for row in poll_agent(client, workspace, "agent-alpha", "target-device-token")] == [fired.id]
    assert poll_agent(client, workspace, "other", "other-device-token") == []
    history_url = route(workspace, f"routines/{routine['id']}/runs")
    assert saved(client.get(history_url, headers=machine(workspace)))["runs"] == [{
        "id": fired.id, "started_at": fired.timestamp, "status": "waiting", "summary": None,
        "channel_name": "routines:agent-alpha",
    }]

    make_due(db, RoutineRecord, routine["id"], "next_fires_at")
    run_due_pass()
    with Session(db.get_bind()) as reader:
        row = reader.get(RoutineRecord, routine["id"])
        assert row.last_fired_at == first_stamp
        assert row.next_fires_at.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)
    assert [row.id for row in committed_messages(db, workspace, "system:routine")] == [fired.id]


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


def test_scheduler_observes_hosted_delivery_only_for_the_silent_watch(client, db, workspace, delivery,
                                                                   drain_workspace_executors):
    """Smoke: Timers.set_status, Routines.stamp_fire, WatchWork.commit and WatchDelivery.dispatch preserve the tick's visible effects."""
    for name in ("origin", "work"):
        room(db, workspace, name)
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name="agent-alpha", provider="openagents",
                            model="test", api_key=""))
    db.add_all([
        WorkspaceMember(workspace_id=workspace["id"], agent_name="other", agent_type="claude"),
        Node(workspace_id=workspace["id"], node_key="target-device", token="target-device-token"),
        Node(workspace_id=workspace["id"], node_key="other-device", token="other-device-token"),
    ])
    db.commit()
    routine = saved(new_routine(client, workspace))
    timer = saved(new_timer(client, workspace))
    watch = saved(new_watch(client, workspace, source="openagents:agent-alpha"))["watch"]
    make_due(db, RoutineRecord, routine["id"], "next_fires_at")
    make_due(db, TimerRecord, timer["id"], "fires_at")
    make_due(db, AgentWatch, watch["id"], "expires_at")

    run_due_pass()
    drain_workspace_executors()

    with Session(db.get_bind()) as reader:
        assert reader.get(TimerRecord, timer["id"]).status == "fired"
        assert reader.get(AgentWatch, watch["id"]).status == "expired"
        assert reader.get(RoutineRecord, routine["id"]).last_fired_at is not None
    timer_post, = committed_messages(db, workspace, "system:timer")
    assert timer_post.payload["content"] == "⏰ Timer fired (set by @agent-alpha): Inspect the queue"
    assert timer_post.metadata_["target_agents"] == ["agent-alpha"]
    assert any(scope == agent_stream.wake_channel(workspace["id"]) and "system:timer" in data.get("m", [])
               for scope, data in delivery.events)
    for agent, token, expected in (("agent-alpha", "target-device-token", [timer_post.id]),
                                   ("other", "other-device-token", [])):
        inbox = poll_agent(client, workspace, agent, token)
        assert [row["id"] for row in inbox if row["source"] == "system:timer"] == expected
    wake, = committed_messages(db, workspace, "system:watch")
    assert wake.metadata_["watch"] == {"ids": [watch["id"]], "kind": "expired",
                                        "subject_agent": None, "subject_thread": "work"}
    assert wake.payload["content"].startswith("⌛ Watch expired — no reply, error or task change from thread work")
    assert [entry["source"] for entry in delivery.invocations] == ["system:watch"]
    assert not delivery.pushes
    assert [data["id"] for scope, data in delivery.events if scope == f"ws:{workspace['id']}:events"] == [wake.id]
