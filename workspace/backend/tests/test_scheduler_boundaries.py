"""Signed and machine Workspace requests through the scheduler driving ports."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.boundary import routines as routine_boundary, watches as watch_boundary
from app.business import routine_schedule, routines, scheduling, watches
from app.business.access import Principal
from app.business.routines import EditRoutine, RoutineFire, RoutineReply
from tests.unit.shared_facts import room_value
from app.models import Node, ThreadGuest, ThreadGuestLink, Workspace, WorkspaceMember
from tests.characterization_helpers import machine, sign_in  # noqa: F401
from tests.fakes.routines import MemoryRoutinePorts
from tests.fakes.scheduling import MemoryMessages, MemoryTimers, MemoryWork
from tests.fakes.watches import MemoryWatchPorts
from tests.scheduler_helpers import new_routine, new_timer, new_watch, post, room, route


NOW = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)


class FrozenClock(datetime):
    """Use the same wall clock in the scheduling rules and fake persistence."""

    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def seed_workspace(db, slug):
    """Seed only Workspace identity and its machine credential."""
    row = Workspace(id=str(uuid4()), name=slug, slug=slug, password_hash=f"{slug}-token")
    db.add(row)
    db.commit()
    return {"id": row.id, "slug": slug, "token": row.password_hash}


@pytest.fixture
def scheduler_boundary(db, monkeypatch):
    """Bind the real Watch, Routine and Timer operations to their memory ports."""
    workspace = seed_workspace(db, "scheduler")
    watch_store = MemoryWatchPorts(workspace["id"], lambda: NOW)
    routine_store = MemoryRoutinePorts(workspace["id"], lambda: NOW)
    routine_store.agents.add("agent-alpha")
    timer_store = MemoryTimers(workspace=workspace["id"], clock=lambda: NOW)
    watch_ops = watches.WatchOperations(
        watch_store, watch_store, watch_store, watch_store, watch_store, watch_store, *watch_store.shared,
    )
    routine_ops = routines.RoutineOperations(
        routine_store, routine_store, routine_store, routine_store, routine_store,
    )
    scheduled = MemoryMessages()
    timer_ops = scheduling.TimerOperations(MemoryWork(), timer_store, scheduled)

    @contextmanager
    def watch_scope(session):
        row = session.get(Workspace, workspace["id"])
        yield SimpleNamespace(viewer=None, workspaces={row.id: row})

    @contextmanager
    def routine_scope(session, workspace_id):
        previous = routine_store.workspace, timer_store.workspace
        routine_store.workspace = timer_store.workspace = workspace_id
        try:
            yield SimpleNamespace(workspace=lambda key: session.get(Workspace, key))
        finally:
            routine_store.workspace, timer_store.workspace = previous

    monkeypatch.setattr(watch_boundary, "_operations", watch_ops)
    monkeypatch.setattr(watch_boundary, "_open_scope", watch_scope)
    monkeypatch.setattr(routine_boundary, "_operations", routine_ops)
    monkeypatch.setattr(routine_boundary, "_timers", timer_ops)
    monkeypatch.setattr(routine_boundary, "_open_scope", routine_scope)
    for module in (watches, routines, routine_schedule, scheduling):
        monkeypatch.setattr(module, "datetime", FrozenClock)
    return SimpleNamespace(workspace=workspace, watches=watch_store, routines=routine_store, timers=timer_store,
                           scheduled=scheduled, routine_ops=routine_ops)


def assert_success(response, expected):
    """Assert the complete success envelope."""
    assert response.status_code == 200, response.text
    assert response.json() == {"code": 0, "message": "ok", "data": expected}


def assert_refusal(response, status, reason):
    """Assert the complete scheduler error envelope."""
    assert response.status_code == status, response.text
    assert response.json() == {"code": status, "message": reason, "data": None}


@pytest.mark.parametrize(("kind", "create"), [("watches", new_watch), ("routines", new_routine), ("timers", new_timer)])
def test_scheduler_routes_map_missing_deleted_and_legacy_open_workspaces(client, db, scheduler_boundary, kind, create):
    binding = scheduler_boundary
    workspace = binding.workspace
    missing = {**workspace, "id": str(uuid4())}
    assert_refusal(client.get(route(missing, kind), headers=machine(workspace)), 404, "Network not found")
    assert_refusal(create(client, missing), 404, "Network not found")
    row = db.get(Workspace, workspace["id"])
    row.status = "deleted"
    db.commit()
    assert_refusal(client.get(route(workspace, kind), headers=machine(workspace)), 401, "Invalid credentials")
    assert_refusal(create(client, workspace), 401, "Invalid credentials")
    row.status = "active"
    row.password_hash = None
    row.require_login = False
    db.commit()
    assert_success(client.get(route(workspace, kind)), {kind: []})
    assert create(client, workspace, headers={}).status_code == 200
    assert len(client.get(route(workspace, kind)).json()["data"][kind]) == 1


@pytest.mark.parametrize("kind", ["routines", "watches", "timers"])
def test_scheduler_list_does_not_accept_a_guest_thread_session(client, db, scheduler_boundary, kind):
    workspace = scheduler_boundary.workspace
    session = "scheduler-guest"
    link = ThreadGuestLink(workspace_id=workspace["id"], channel_name="origin", token="scheduler-guest-link",
                           created_by="share:anonymous")
    db.add(link)
    db.flush()
    db.add(ThreadGuest(link_id=link.id, display_name="Guest", session_hash=sha256(session.encode()).hexdigest()))
    db.commit()

    response = client.get(route(workspace, kind), headers={"X-Guest-Session": session})

    assert_refusal(response, 401, "Invalid credentials")


def test_watch_route_envelopes_and_list_filters(client, scheduler_boundary):
    workspace = scheduler_boundary.workspace
    assert_refusal(new_watch(client, workspace, headers={}, source="openagents:yumi"),
                   401, "Invalid credentials")
    created = new_watch(client, workspace, minutes=30, source="openagents:yumi", note="Watch this")
    identifier = created.json()["data"]["watch"]["id"]
    payload = {
        "id": identifier, "watcher": "yumi", "origin_channel": "origin", "subject_kind": "thread",
        "subject": "work", "note": "Watch this", "expires_at": (NOW + timedelta(minutes=30)).isoformat(),
        "max_fires": 10, "fires": 0, "status": "active", "last_fired_at": None, "created_at": NOW.isoformat(),
    }
    assert_success(created, {"watch": payload, "refreshed": False})
    assert_success(client.get(route(workspace, "watches") + "&source=openagents:yumi", headers=machine(workspace)),
                   {"watches": [payload]})
    for minutes in (5, 60):
        payload["expires_at"] = (NOW + timedelta(minutes=minutes)).isoformat()
        assert_success(new_watch(client, workspace, source="openagents:yumi", minutes=minutes),
                       {"watch": payload, "refreshed": True})
    assert_success(client.get(route(workspace, "watches"), headers=machine(workspace)), {"watches": [payload]})
    other_room = new_watch(client, workspace, channel="other", source="openagents:yumi")
    assert other_room.status_code == 200
    assert new_watch(client, workspace, source="openagents:other").status_code == 200
    source_only = client.get(route(workspace, "watches") + "&source=openagents:yumi", headers=machine(workspace))
    assert source_only.status_code == 200
    assert {row["id"] for row in source_only.json()["data"]["watches"]} == {
        identifier, other_room.json()["data"]["watch"]["id"],
    }
    assert_success(client.get(route(workspace, "watches") + "&source=openagents:yumi&channel=origin",
                              headers=machine(workspace)), {"watches": [payload]})
    assert_success(client.delete(f"/v1/watches/{identifier}?network=ignored", headers=machine(workspace)),
                   {"id": identifier, "status": "stopped"})
    assert_refusal(client.delete(f"/v1/watches/{identifier}", headers=machine(workspace)), 400, "Watch is already stopped")
    assert_refusal(client.delete("/v1/watches/missing", headers=machine(workspace)), 404, "Watch not found")
    remaining = client.get(route(workspace, "watches"), headers=machine(workspace)).json()["data"]["watches"]
    assert len(remaining) == 2 and all(row["id"] != identifier for row in remaining)
    for row in remaining:
        assert_success(client.delete(route(workspace, f"watches/{row['id']}"), headers=machine(workspace)),
                       {"id": row["id"], "status": "stopped"})
    assert_success(client.get(route(workspace, "watches"), headers=machine(workspace)), {"watches": []})


def test_signed_viewer_can_stop_the_readable_watch_and_cannot_see_hidden_origins(client, scheduler_boundary, sign_in):
    binding = scheduler_boundary
    workspace = binding.workspace
    viewer = sign_in(workspace, "observer", "viewer")
    member = sign_in(workspace, "mia", "member")
    binding.watches.unreadable_room("private")
    # The signed viewer and member read the default origin; the viewer may use agent-alpha.
    observer = Principal("human", email="observer@issue.test", role="viewer")
    binding.watches.readable_room("origin", observer, Principal("human", email="mia@issue.test", role="member"))
    binding.watches.room_access.usable_agents.add((observer, "agent-alpha"))
    assert_refusal(new_watch(client, workspace, headers=member, source="openagents:yumi", subject="private"),
                   403, "No access to the thread to watch")
    assert_refusal(new_watch(client, workspace, headers=member, source="openagents:yumi", subject="nope"),
                   404, "Thread not found: nope")
    assert_refusal(new_watch(client, workspace, headers={}, source="bad"), 401, "Invalid credentials")
    assert_refusal(new_watch(client, workspace, headers=viewer, source="bad", channel="missing"),
                   400, "source must be an agent address (openagents:<name>)")
    assert_refusal(new_watch(client, workspace, headers=viewer, channel="private", subject="missing"),
                   403, "No access to the thread the watch reports to")
    hidden = [new_watch(client, workspace, channel=channel, subject="origin").json()["data"]["watch"]["id"]
              for channel in ("private", "missing")]
    readable = new_watch(client, workspace, headers=viewer, subject_kind="agent", subject="agent-alpha")
    assert readable.status_code == 200
    watch = readable.json()["data"]["watch"]
    assert_success(client.get(route(workspace, "watches"), headers=viewer), {"watches": [watch]})
    for identifier in hidden:
        assert_refusal(client.delete(route(workspace, f"watches/{identifier}"), headers=viewer),
                       403, "No access to this watch")
    identifier = watch["id"]
    assert_success(client.delete(f"/v1/watches/{identifier}?network=ignored", headers=viewer),
                   {"id": identifier, "status": "stopped"})
    assert_refusal(client.delete(route(workspace, f"watches/{identifier}"), headers=viewer),
                   400, "Watch is already stopped")
    assert binding.watches.persisted[identifier].status == "stopped"
    assert binding.watches.messages == []


def test_timer_route_envelopes_and_list_filter(client, scheduler_boundary):
    workspace = scheduler_boundary.workspace
    response = new_timer(client, workspace, source="unverified", channel="nonexistent", delay=86_400, thread_id="thread")
    identifier = response.json()["data"]["id"]
    payload = {
        "id": identifier, "message": "Inspect the queue", "delay_seconds": 86_400,
        "fires_at": (NOW + timedelta(days=1)).isoformat(), "status": "active", "created_by": "unverified",
        "channel_name": "nonexistent", "thread_id": "thread", "created_at": NOW.isoformat(),
    }
    assert_success(response, payload)
    assert new_timer(client, workspace).status_code == 200
    rows = scheduler_boundary.timers.rows
    assert_success(client.get(route(workspace, "timers") + "&channel=nonexistent",
                              headers=machine(workspace)), {"timers": [payload]})
    assert_success(client.delete(f"/v1/timers/{identifier}?network=ignored", headers=machine(workspace)),
                   {"id": identifier, "status": "cancelled"})
    assert_refusal(client.delete("/v1/timers/missing", headers=machine(workspace)), 404, "Timer not found")
    assert_refusal(client.delete(f"/v1/timers/{identifier}", headers=machine(workspace)), 400, "Timer is already cancelled")
    for invalid in (0, 86_401):
        assert_refusal(new_timer(client, workspace, delay=invalid), 400, "delay must be between 1 and 86400 seconds")
    assert rows[identifier].status == "cancelled" and scheduler_boundary.scheduled.posts == []


def test_routine_route_envelopes_and_history(client, scheduler_boundary, sign_in):
    binding = scheduler_boundary
    workspace = binding.workspace
    viewer = sign_in(workspace, "observer", "viewer")
    created = new_routine(client, workspace, headers=viewer, source_channel="", channel="origin", thread_id="thread")
    identifier = created.json()["data"]["id"]
    payload = {
        "id": identifier, "name": "Queue check", "message": "Inspect the queue", "context": "Use the saved instructions.",
        "schedule_hour": None, "schedule_minute": None, "schedule_days": None, "schedule_interval_minutes": 60,
        "timezone": "UTC", "next_fires_at": (NOW + timedelta(hours=1)).isoformat(), "last_fired_at": None,
        "status": "active", "created_by": "agent-alpha", "channel_name": "routines:agent-alpha", "thread_id": "thread",
        "source_channel_name": "origin", "created_at": NOW.isoformat(),
    }
    assert_success(created, payload)
    unlinked = new_routine(client, workspace, name="Unlinked", interval_minutes=30,
                           channel="no-such-origin", context="", conversation_history="Check the pending reports")
    prepare, = (entry for entry in binding.routines.events if isinstance(entry, tuple) and entry[0] == "prepare")
    assert prepare[1:3] == ("Unlinked", "Inspect the queue")
    assert prepare[-1] == "Check the pending reports"
    unlinked_id = unlinked.json()["data"]["id"]
    unlinked_payload = {
        **payload, "id": unlinked_id, "name": "Unlinked", "context": "Instructions for Inspect the queue",
        "schedule_interval_minutes": 30,
        "next_fires_at": (NOW + timedelta(minutes=30)).isoformat(), "source_channel_name": None, "thread_id": None,
    }
    assert_success(unlinked, unlinked_payload)
    queued = f"routines/{identifier}"
    timestamp = int(NOW.timestamp() * 1000)
    binding.routines.fires[(workspace["id"], identifier)] = [
        RoutineFire("latest", timestamp, "routines:agent-alpha", None, [RoutineReply("chat", "", "Ready")]),
        RoutineFire("older", timestamp - 10, "routines:agent-alpha", timestamp, []),
    ]
    latest = {"id": "latest", "started_at": timestamp, "channel_name": "routines:agent-alpha",
              "status": "responded", "summary": "Ready"}
    assert_success(client.get(route(workspace, "routines") + "&channel=origin", headers=machine(workspace)),
                   {"routines": [{**payload, "latest_run": latest}]})
    assert_success(client.get(route(workspace, f"{queued}/runs") + "&limit=1", headers=machine(workspace)),
                   {"runs": [latest]})
    assert_success(client.post(route(workspace, f"{queued}/run"), headers=machine(workspace)), {"status": "queued"})
    assert_success(client.get(route(workspace, "routines"), headers=machine(workspace)), {"routines": [
        {**payload, "next_fires_at": NOW.isoformat(), "latest_run": latest},
        {**unlinked_payload, "latest_run": None},
    ]})
    assert_success(client.get(route(workspace, "routines") + "&channel=routines:agent-alpha",
                              headers=machine(workspace)), {"routines": [
        {**payload, "next_fires_at": NOW.isoformat(), "latest_run": latest},
        {**unlinked_payload, "latest_run": None},
    ]})
    patched = client.patch(f"/v1/{queued}", headers=machine(workspace),
                           json={"network": workspace["id"], "status": "paused", "name": "Paused"})
    assert_success(patched, {**payload, "status": "paused", "name": "Paused", "next_fires_at": NOW.isoformat()})
    assert_refusal(client.post(route(workspace, f"{queued}/run"), headers=machine(workspace)),
                   400, "Resume the routine before running it")
    assert_success(client.delete(f"/v1/{queued}", headers=machine(workspace)),
                   {"id": identifier, "status": "cancelled"})
    assert_refusal(client.delete(f"/v1/{queued}", headers=machine(workspace)), 400, "Routine is already cancelled")
    assert_success(client.get(route(workspace, "routines"), headers=machine(workspace)),
                   {"routines": [{**unlinked_payload, "latest_run": None}]})
    for schedule, fields, next_fire in (
        ({"hour": 8, "minute": 30}, (8, 30, None), NOW.replace(hour=8, minute=30)),
        ({"interval_minutes": 15}, (None, None, 15), NOW + timedelta(minutes=15)),
        ({"interval_minutes": 3}, (None, None, 3), NOW + timedelta(minutes=3)),
    ):
        response = client.post("/v1/routines", headers=machine(workspace), json={
            "network": workspace["id"], "name": "Probe", "message": "ping",
            "channel": "origin", "source": "openagents:agent-alpha", **schedule,
        })
        assert response.status_code == 200, response.text
        row = response.json()["data"]
        assert (row["schedule_hour"], row["schedule_minute"], row["schedule_interval_minutes"]) == fields
        assert row["next_fires_at"] == next_fire.isoformat()


def test_routine_create_preserves_the_server_error_from_a_queue_write(client, scheduler_boundary, monkeypatch):
    async def fail_agreement(caller, agreement):
        raise IntegrityError("INSERT INTO channels", {}, Exception("duplicate queue key"))

    monkeypatch.setattr(scheduler_boundary.routine_ops, "agree_routine", fail_agreement)
    with TestClient(client.app, raise_server_exceptions=False) as boundary:
        response = new_routine(boundary, scheduler_boundary.workspace)

    assert (response.status_code, response.text) == (500, "Internal Server Error")


def test_routine_delete_passes_the_capture_from_before_authorization(client, scheduler_boundary, monkeypatch):
    binding = scheduler_boundary
    workspace = binding.workspace
    created = new_routine(client, workspace)
    assert created.status_code == 200
    identifier = created.json()["data"]["id"]
    authorize = routine_boundary._request_access.authorize_request
    capture = binding.routine_ops.routine_for_cancel
    received = []

    def read_cancel(routine_id):
        result = capture(routine_id)
        received.append(result.status)
        return result

    def authorize_after_other_cancel(row, credentials):
        assert received == ["active"]
        original = binding.routines.rows[identifier]
        binding.routines.rows[identifier] = replace(original, status="cancelled")
        return authorize(row, credentials)

    monkeypatch.setattr(binding.routine_ops, "routine_for_cancel", read_cancel)
    monkeypatch.setattr(routine_boundary._request_access, "authorize_request", authorize_after_other_cancel)
    response = client.delete(f"/v1/routines/{identifier}", headers=machine(workspace))

    assert_success(response, {"id": identifier, "status": "cancelled"})
    assert received == ["active"]
    assert binding.routines.rows[identifier].status == "cancelled"


def test_routine_detail_routes_reject_missing_and_foreign_workspace_credentials(client, db, scheduler_boundary):
    workspace = scheduler_boundary.workspace
    other = seed_workspace(db, "other")
    created = new_routine(client, workspace)
    identifier = created.json()["data"]["id"]
    for request, suffix in ((client.get, "runs"), (client.post, "run")):
        path = f"routines/{identifier}/{suffix}"
        assert_refusal(request(route(workspace, path)), 401, "Invalid credentials")
        assert_refusal(request(route(other, path), headers=machine(other)), 404, "Routine not found")
    assert_refusal(client.patch(f"/v1/routines/{identifier}", json={"network": other["id"], "name": "Wrong"},
                                headers=machine(other)), 404, "Routine not found")
    assert_refusal(client.patch(f"/v1/routines/{identifier}", json={"network": workspace["id"], "name": "Wrong"}),
                   401, "Invalid credentials")
    assert_refusal(client.patch(f"/v1/routines/{identifier}", json={"network": workspace["id"], "name": "Wrong"},
                                headers={"X-Workspace-Token": "not-the-token"}), 401, "Invalid credentials")
    assert_refusal(client.patch("/v1/routines/missing", json={"network": workspace["id"], "name": "Wrong"},
                                headers=machine(workspace)), 404, "Routine not found")
    assert_refusal(client.delete(f"/v1/routines/{identifier}", headers=machine(other)), 401, "Invalid credentials")
    assert_refusal(client.delete("/v1/routines/missing", headers=machine(workspace)), 404, "Routine not found")
    assert_refusal(client.get(f"/v1/routines/{identifier}/runs?network=missing", headers=machine(workspace)),
                   401, "Invalid credentials")
    assert_success(client.get(route(workspace, "routines"), headers=machine(workspace)),
                   {"routines": [{**created.json()["data"], "latest_run": None}]})
    personal = new_routine(client, workspace, source="yumi")
    assert personal.status_code == 403
    assert personal.json() == {"detail": "Yumi is your personal assistant. Open a direct conversation with Yumi instead."}


def test_signed_daily_routine_wire_preserves_the_phone_and_web_schedule(client, scheduler_boundary, sign_in):
    workspace = scheduler_boundary.workspace
    headers = sign_in(workspace, "routine-member")
    when = NOW.replace(hour=9, minute=15)
    created = client.post("/v1/routines", params={"network": workspace["id"]}, headers=headers, json={
        "network": workspace["id"], "name": "Weekday report", "message": "Read the overnight report",
        "source": "openagents:agent-alpha", "channel": "origin", "hour": 9, "minute": 15, "days": [0, 1, 2, 3, 4],
    })
    identifier = created.json()["data"]["id"]
    expect = {
        "id": identifier, "name": "Weekday report", "message": "Read the overnight report",
        "context": "Instructions for Read the overnight report", "schedule_hour": 9, "schedule_minute": 15, "schedule_days": [0, 1, 2, 3, 4],
        "schedule_interval_minutes": None, "timezone": "UTC", "next_fires_at": when.isoformat(),
        "last_fired_at": None, "status": "active", "created_by": "agent-alpha", "channel_name": "routines:agent-alpha",
        "thread_id": None, "source_channel_name": "origin", "created_at": NOW.isoformat(),
    }
    assert_success(created, expect)
    edited = client.patch(f"/v1/routines/{identifier}", headers=headers, json={
        "network": workspace["id"], "name": "Report", "message": "Read the overnight report",
        "source": "agent-alpha", "source_channel": "origin",
        "hour": 9, "minute": 15, "days": [0, 1, 2, 3, 4], "context": "Report only new items",
    })
    updated = {**expect, "name": "Report", "context": "Report only new items"}
    assert_success(edited, updated)
    assert_success(client.get(route(workspace, "routines"), headers=headers),
                   {"routines": [{**updated, "latest_run": None}]})



def test_http_error_and_cancelled_chat_reach_the_watch_follow_up(client, db, scheduler_boundary, monkeypatch):
    workspace = scheduler_boundary.workspace
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-alpha", agent_type="claude"))
    db.commit()
    room(db, workspace, "work")
    received = []
    monkeypatch.setattr(watch_boundary, "wake_watchers", lambda network, snapshot: received.append((network, snapshot)))

    explicit = post(client, workspace, message_type="error", content="Authentication failed")
    cancelled = post(client, workspace, message_type="chat", metadata={"status_kind": "cancelled"}, content="Stopped")

    assert [(network, snapshot["id"], snapshot["payload"]["message_type"],
             (snapshot["metadata"] or {}).get("status_kind")) for network, snapshot in received] == [
        (workspace["id"], explicit["id"], "error", None),
        (workspace["id"], cancelled["id"], "chat", "cancelled"),
    ]


def test_routine_patch_decodes_changed_values_without_resending_the_task(client, scheduler_boundary, monkeypatch):
    binding = scheduler_boundary
    workspace = binding.workspace
    binding.routines.source_rooms.update({
        "new-source": room_value("new-source"),
        "deleted": room_value("deleted", status="deleted"),
        "routines:agent-alpha": room_value("routines:agent-alpha"),
    })
    headers = machine(workspace)
    created = new_routine(client, workspace, hour=8, minute=30, days=[0], interval_minutes=None,
                          channel="origin", source_channel="")
    assert created.status_code == 200, created.text
    original = created.json()["data"]
    assert original["source_channel_name"] == "origin"
    identifier = original["id"]
    received = []
    agree = binding.routine_ops.agree_routine

    async def record(caller, request):
        received.append(request)
        return await agree(caller, request)

    monkeypatch.setattr(binding.routine_ops, "agree_routine", record)
    for fields, command, expected in (
        ({"hour": 10}, EditRoutine(identifier, routine_schedule.RoutineScheduleInput(hour=10)),
         (10, 30, [0], "origin")),
        ({"days": [2, 4]}, EditRoutine(identifier, routine_schedule.RoutineScheduleInput(days=[2, 4])),
         (10, 30, [2, 4], "origin")),
        ({"source_channel": "new-source"},
         EditRoutine(identifier, routine_schedule.RoutineScheduleInput(), source_channel="new-source"),
         (10, 30, [2, 4], "new-source")),
    ):
        response = client.patch(f"/v1/routines/{identifier}", headers=headers,
                                json={"network": workspace["id"], **fields})
        assert response.status_code == 200, response.text
        assert received.pop() == command
        row = response.json()["data"]
        assert tuple(row[key] for key in ("schedule_hour", "schedule_minute", "schedule_days", "source_channel_name")) == expected
        assert (row["channel_name"], row["message"]) == (original["channel_name"], original["message"])

    assert_refusal(client.patch(f"/v1/routines/{identifier}", headers=headers, json={
        "network": workspace["id"], "interval_minutes": 0,
    }), 400, "interval_minutes must be 1-1440")
    assert received.pop() == EditRoutine(identifier, routine_schedule.RoutineScheduleInput(interval_minutes=0))

    for invalid in ("", "deleted", "routines:agent-alpha"):
        assert_refusal(client.patch(f"/v1/routines/{identifier}", headers=headers, json={
            "network": workspace["id"], "source_channel": invalid,
        }), 400, "Source conversation not found")
        assert received.pop() == EditRoutine(identifier, routine_schedule.RoutineScheduleInput(), source_channel=invalid)
        assert binding.routines.rows[identifier].source_channel_name == "new-source"



def test_routine_create_refuses_an_explicit_source_outside_the_workspace(client, scheduler_boundary):
    workspace = scheduler_boundary.workspace
    response = new_routine(client, workspace, interval_minutes=60, source_channel="other-private-thread")
    assert response.status_code == 400



def test_watch_create_refuses_the_current_thread(client, scheduler_boundary):
    workspace = scheduler_boundary.workspace
    response = new_watch(client, workspace, channel="origin", subject="origin")
    assert response.status_code == 400



def test_routine_create_rejects_an_unknown_agent_on_the_wire(client, scheduler_boundary):
    response = new_routine(client, scheduler_boundary.workspace, interval_minutes=15, source="openagents:not-a-real-agent")
    assert response.status_code == 403
    assert "not a member" in response.json()["message"].lower()


@pytest.mark.parametrize(("created", "change", "expected"), [
    ({"hour": 8, "minute": 30, "days": [0, 1], "interval_minutes": None},
     {"interval_minutes": 30}, (None, None, None, 30)),
    ({"interval_minutes": 30}, {"hour": 9, "minute": 15}, (9, 15, None, None)),
], ids=["daily-to-interval", "interval-to-daily"])
def test_routine_patch_returns_the_switched_schedule_on_the_wire(client, scheduler_boundary, created, change, expected):
    workspace = scheduler_boundary.workspace
    identifier = new_routine(client, workspace, **created).json()["data"]["id"]
    response = client.patch(f"/v1/routines/{identifier}", headers=machine(workspace),
                            json={"network": workspace["id"], **change})
    assert response.status_code == 200
    row = response.json()["data"]
    assert tuple(row[field] for field in ("schedule_hour", "schedule_minute", "schedule_days",
                                          "schedule_interval_minutes")) == expected



def test_routine_patch_returns_the_reassigned_agent_and_queue(client, scheduler_boundary):
    workspace = scheduler_boundary.workspace
    scheduler_boundary.routines.agents.add("agent-beta")
    identifier = new_routine(client, workspace, interval_minutes=30).json()["data"]["id"]
    response = client.patch(f"/v1/routines/{identifier}", headers=machine(workspace),
                            json={"network": workspace["id"], "source": "openagents:agent-beta"})

    row = response.json()["data"]
    assert (row["created_by"], row["channel_name"]) == ("agent-beta", "routines:agent-beta")



def test_routine_list_and_guest_summary_show_both_stored_schedule_fields(client, db, scheduler_boundary):
    from dataclasses import replace

    from app.boundary.routines import shared_routine_summaries
    from app.business.routine_schedule import StoredSchedule

    workspace = scheduler_boundary.workspace
    headers = machine(workspace)
    identified = new_routine(client, workspace, interval_minutes=15, source_channel="origin").json()["data"]
    routine_id = identified["id"]
    rows = scheduler_boundary.routines.rows
    rows[routine_id] = replace(rows[routine_id], stored_schedule=StoredSchedule(None, 30, None, 15))

    full, = client.get(route(workspace, "routines"), headers=headers).json()["data"]["routines"]
    assert tuple(full[field] for field in ("schedule_hour", "schedule_minute", "schedule_days",
                                           "schedule_interval_minutes")) == (None, 30, None, 15)
    guest, = shared_routine_summaries(db, workspace["id"], "origin")
    assert tuple(guest[field] for field in ("scheduleHour", "scheduleMinute", "scheduleDays",
                                            "scheduleIntervalMinutes")) == (None, 30, None, 15)

    run = f"/v1/routines/{routine_id}/run?network={workspace['id']}"
    runs = f"/v1/routines/{routine_id}/runs?network={workspace['id']}"
    assert_success(client.get(runs, headers=headers), {"runs": []})
    assert_success(client.post(run, headers=headers), {"status": "queued"})


@pytest.fixture
def credential_matrix(db, scheduler_boundary, sign_in):
    workspace = scheduler_boundary.workspace
    db.add_all([
        Node(workspace_id=workspace["id"], node_key="unscoped", token="unscoped-token"),
        Node(workspace_id=workspace["id"], node_key="scoped", token="scoped-token",
             scope_channel="origin", scope_agent="agent-alpha"),
    ])
    db.commit()
    member = sign_in(workspace, "member")
    viewer = sign_in(workspace, "viewer", "viewer")
    return {
        "machine": (machine(workspace), True),
        "machine-repeated-as-bearer": (
            {**machine(workspace), "Authorization": f"Bearer {workspace['token']}"}, True,
        ),
        "device": ({"X-Workspace-Token": "unscoped-token"}, True),
        "scoped": ({"X-Workspace-Token": "scoped-token"}, False),
        "member": (member, True),
        "viewer": (viewer, True),
        "viewer-and-scoped": ({**viewer, "X-Workspace-Token": "scoped-token"}, True),
        "invalid-bearer-and-machine": ({**machine(workspace), "Authorization": "Bearer bad-session"}, False),
        "missing": ({}, False),
    }


@pytest.mark.parametrize("kind", ["watches", "routines", "timers"])
def test_workspace_gate_preserves_read_and_write_roles(client, scheduler_boundary, credential_matrix, kind):
    workspace = scheduler_boundary.workspace
    create, get_rows = {
        "watches": (new_watch, lambda: scheduler_boundary.watches.persisted),
        "routines": (new_routine, lambda: scheduler_boundary.routines.rows),
        "timers": (new_timer, lambda: scheduler_boundary.timers.rows),
    }[kind]
    # The signed member and viewer read the default origin and subject rooms.
    people = (Principal("human", email="member@issue.test", role="member"),
              Principal("human", email="viewer@issue.test", role="viewer"))
    for room_name in ("origin", "work"):
        scheduler_boundary.watches.readable_room(room_name, *people)
    previous_ids = set()
    for name, (headers, accepted) in credential_matrix.items():
        read = client.get(route(workspace, kind), headers=headers)
        write_fields = {"source": f"openagents:watcher-{name}"} if kind == "watches" else {}
        result = create(client, workspace, headers=headers, **write_fields)
        if accepted:
            assert read.status_code == 200, read.text
            assert result.status_code == 200, result.text
        else:
            assert_refusal(read, 401, "Invalid credentials")
            assert_refusal(result, 401, "Invalid credentials")
        ids = set(get_rows())
        assert len(ids - previous_ids) == int(accepted), name
        assert previous_ids <= ids
        previous_ids = ids
