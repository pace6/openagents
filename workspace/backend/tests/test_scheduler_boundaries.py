"""Signed and machine Workspace requests through the scheduler driving ports."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.boundary import routines as routine_boundary, watches as watch_boundary
from app.business import routine_schedule, routines, scheduling, watches
from app.business.routines import RoutineFire, RoutineReply
from app.models import Node, Workspace
from tests.characterization_helpers import machine, sign_in  # noqa: F401
from tests.fakes.routines import MemoryRoutinePorts
from tests.fakes.scheduling import MemoryMessages, MemoryTimers, MemoryWork
from tests.fakes.watches import MemoryWatchPorts
from tests.scheduler_helpers import new_routine, new_timer, new_watch, route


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
        watch_store, watch_store, watch_store, watch_store, watch_store, watch_store,
    )
    routine_ops = routines.RoutineOperations(
        routine_store, routine_store, routine_store, routine_store, routine_store,
    )
    timer_ops = scheduling.TimerOperations(MemoryWork(), timer_store, MemoryMessages())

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
    return SimpleNamespace(workspace=workspace, watches=watch_store, routines=routine_store, timers=timer_store)


def assert_success(response, expected):
    """Assert the complete success envelope."""
    assert response.status_code == 200, response.text
    assert response.json() == {"code": 0, "message": "ok", "data": expected}


def assert_refusal(response, status, reason):
    """Assert the complete scheduler error envelope."""
    assert response.status_code == status, response.text
    assert response.json() == {"code": status, "message": reason, "data": None}


@pytest.fixture
def credential_matrix(db, scheduler_boundary, sign_in):
    """Seed the device, scoped and signed member and viewer access cases."""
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


@pytest.mark.parametrize(("kind", "create"), [("watches", new_watch), ("routines", new_routine), ("timers", new_timer)])
def test_scheduler_routes_keep_authoritative_credentials(client, scheduler_boundary, credential_matrix, kind, create):
    binding = scheduler_boundary
    rows = getattr(binding, kind).rows
    workspace = binding.workspace
    for name, (headers, allowed) in credential_matrix.items():
        previous = set(rows)
        response = client.get(route(workspace, kind), headers=headers)
        fields = {"source": f"openagents:watcher-{name}"} if kind == "watches" else {}
        created = create(client, workspace, headers=headers, **fields)
        if allowed:
            assert response.status_code == created.status_code == 200, name
        else:
            assert_refusal(response, 401, "Invalid credentials")
            assert_refusal(created, 401, "Invalid credentials")
        assert len(set(rows) - previous) == int(allowed), name
        assert previous <= set(rows)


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


def test_watch_route_envelopes_and_list_filters(client, scheduler_boundary):
    workspace = scheduler_boundary.workspace
    created = new_watch(client, workspace, minutes=30, note="Watch this")
    identifier = created.json()["data"]["watch"]["id"]
    payload = {
        "id": identifier, "watcher": "watcher", "origin_channel": "origin", "subject_kind": "thread",
        "subject": "work", "note": "Watch this", "expires_at": (NOW + timedelta(minutes=30)).isoformat(),
        "max_fires": 10, "fires": 0, "status": "active", "last_fired_at": None, "created_at": NOW.isoformat(),
    }
    assert_success(created, {"watch": payload, "refreshed": False})
    assert_success(new_watch(client, workspace, minutes=30), {"watch": payload, "refreshed": True})
    assert new_watch(client, workspace, channel="other").status_code == 200
    assert new_watch(client, workspace, source="openagents:other").status_code == 200
    assert_success(client.get(route(workspace, "watches") + "&source=openagents:watcher&channel=origin",
                              headers=machine(workspace)), {"watches": [payload]})
    assert_success(client.delete(f"/v1/watches/{identifier}?network=ignored", headers=machine(workspace)),
                   {"id": identifier, "status": "stopped"})
    assert_refusal(client.delete(f"/v1/watches/{identifier}", headers=machine(workspace)), 400, "Watch is already stopped")
    assert_refusal(client.delete("/v1/watches/missing", headers=machine(workspace)), 404, "Watch not found")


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
    assert_success(client.get(route(workspace, "timers") + "&channel=nonexistent",
                              headers=machine(workspace)), {"timers": [payload]})
    assert_success(client.delete(f"/v1/timers/{identifier}?network=ignored", headers=machine(workspace)),
                   {"id": identifier, "status": "cancelled"})
    assert_refusal(client.delete("/v1/timers/missing", headers=machine(workspace)), 404, "Timer not found")
    assert_refusal(client.delete(f"/v1/timers/{identifier}", headers=machine(workspace)), 400, "Timer is already cancelled")
    assert_refusal(new_timer(client, workspace, delay=0), 400, "delay must be between 1 and 86400 seconds")


def test_routine_route_envelopes_and_history(client, scheduler_boundary):
    binding = scheduler_boundary
    workspace = binding.workspace
    created = new_routine(client, workspace, source_channel="origin", thread_id="thread")
    identifier = created.json()["data"]["id"]
    payload = {
        "id": identifier, "name": "Queue check", "message": "Inspect the queue", "context": "Use the saved instructions.",
        "schedule_hour": None, "schedule_minute": None, "schedule_days": None, "schedule_interval_minutes": 60,
        "timezone": "UTC", "next_fires_at": (NOW + timedelta(hours=1)).isoformat(), "last_fired_at": None,
        "status": "active", "created_by": "agent-alpha", "channel_name": "routines:agent-alpha", "thread_id": "thread",
        "source_channel_name": "origin", "created_at": NOW.isoformat(),
    }
    assert_success(created, payload)
    assert new_routine(client, workspace, name="Unlinked").status_code == 200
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
    patched = client.patch(f"/v1/{queued}", headers=machine(workspace),
                           json={"network": workspace["id"], "status": "paused", "name": "Paused"})
    assert_success(patched, {**payload, "status": "paused", "name": "Paused", "next_fires_at": NOW.isoformat()})
    assert_refusal(client.post(route(workspace, f"{queued}/run"), headers=machine(workspace)),
                   400, "Resume the routine before running it")
    assert_success(client.delete(f"/v1/{queued}", headers=machine(workspace)),
                   {"id": identifier, "status": "cancelled"})
    assert_refusal(client.delete(f"/v1/{queued}", headers=machine(workspace)), 400, "Routine is already cancelled")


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
    personal = new_routine(client, workspace, source="yumi")
    assert personal.status_code == 403
    assert personal.json() == {"detail": "Yumi is your personal assistant. Open a direct conversation with Yumi instead."}


def test_signed_daily_routine_wire_preserves_the_phone_and_web_schedule(client, scheduler_boundary, sign_in):
    workspace = scheduler_boundary.workspace
    headers = sign_in(workspace, "routine-member")
    when = NOW.replace(hour=9, minute=15)
    created = new_routine(client, workspace, headers=headers, interval_minutes=None, hour=9, minute=15,
                          days=[0, 1, 2, 3, 4], channel="origin")
    identifier = created.json()["data"]["id"]
    expect = {
        "id": identifier, "name": "Queue check", "message": "Inspect the queue", "context": "Use the saved instructions.",
        "schedule_hour": 9, "schedule_minute": 15, "schedule_days": [0, 1, 2, 3, 4],
        "schedule_interval_minutes": None, "timezone": "UTC", "next_fires_at": when.isoformat(),
        "last_fired_at": None, "status": "active", "created_by": "agent-alpha", "channel_name": "routines:agent-alpha",
        "thread_id": None, "source_channel_name": "origin", "created_at": NOW.isoformat(),
    }
    assert_success(created, expect)
    edited = client.patch(f"/v1/routines/{identifier}", headers=headers, json={
        "network": workspace["id"], "name": "Report", "source": "agent-alpha", "source_channel": "origin",
        "hour": 9, "minute": 15, "days": [0, 1, 2, 3, 4], "context": "Report only new items",
    })
    updated = {**expect, "name": "Report", "context": "Report only new items"}
    assert_success(edited, updated)
    assert_success(client.get(route(workspace, "routines"), headers=headers),
                   {"routines": [{**updated, "latest_run": None}]})
