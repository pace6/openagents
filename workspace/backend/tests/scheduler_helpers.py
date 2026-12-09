"""Set up scheduler cases and observe their public effects."""

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.boundary.jobs import run_due_pass as run_scheduler_pass
from app.models import Channel, EventRecord
from app.services import agent_stream, cloud_agent
from tests.characterization_helpers import machine, saved


def wait_for_blocked_writer(engine, holder, query, future):
    """Wait for PostgreSQL's actual lock dependency before releasing the holder."""
    deadline = time.monotonic() + 2.5
    sql = text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_stat_activity
            WHERE datname = current_database() AND query LIKE :query
              AND :holder = ANY(pg_blocking_pids(pid))
        )
    """)
    with engine.connect() as reader:
        while time.monotonic() < deadline:
            if future.done():
                pytest.fail(f"Writer finished before blocking: {future.result()}")
            reader.execute(text("SELECT pg_stat_clear_snapshot()"))
            if reader.scalar(sql, {"query": query, "holder": holder}):
                return
            time.sleep(0.02)
    pytest.fail(f"PostgreSQL did not observe a writer waiting on PID {holder}")


def run_due_pass():
    asyncio.run(run_scheduler_pass())


def route(workspace, path):
    return f"/v1/{path}?network={workspace['id']}"


def room(db, workspace, name, *, visibility="public", owner=None):
    db.add(Channel(workspace_id=workspace["id"], name=name, title=name.title(),
                   created_by="system:test", visibility=visibility, owner_email=owner))
    db.commit()
    return name


def new_watch(client, workspace, *, headers=None, **fields):
    body = {"network": workspace["id"], "source": "openagents:watcher",
            "channel": "origin", "subject_kind": "thread", "subject": "work"}
    return client.post("/v1/watches", headers=machine(workspace) if headers is None else headers,
                       json={**body, **fields})


def new_timer(client, workspace, *, headers=None, **fields):
    body = {"network": workspace["id"], "source": "openagents:agent-alpha",
            "channel": "origin", "delay": 60, "message": "Inspect the queue"}
    return client.post("/v1/timers", headers=machine(workspace) if headers is None else headers,
                       json={**body, **fields})


def new_routine(client, workspace, *, headers=None, **fields):
    body = {"network": workspace["id"], "source": "openagents:agent-alpha",
            "name": "Queue check", "message": "Inspect the queue", "context": "Use the saved instructions.",
            "interval_minutes": 60}
    return client.post("/v1/routines", headers=machine(workspace) if headers is None else headers,
                       json={**body, **fields})


def post(client, workspace, channel="work", source="openagents:agent-alpha",
         content="Queue is clear", metadata=None, target=None, visibility="channel", **payload):
    return saved(client.post("/v1/events", headers=machine(workspace), json={
        "network": workspace["id"], "type": "workspace.message.posted", "source": source,
        "target": target or f"channel/{channel}", "visibility": visibility, "payload": {"content": content, **payload},
        "metadata": metadata or {},
    }))


def poll_agent(client, workspace, agent, token):
    return saved(client.get(route(workspace, "events") + f"&target_agents={agent}&type=workspace.message.posted",
                            headers={"X-Workspace-Token": token, "X-Agent-Name": agent}))["events"]


def committed_messages(db, workspace, source):
    with Session(db.get_bind()) as reader:
        return reader.scalars(select(EventRecord).where(EventRecord.network_id == workspace["id"],
                                                        EventRecord.type == "workspace.message.posted",
                                                        EventRecord.source == source)
                              .order_by(EventRecord.timestamp, EventRecord.id)).all()


def make_due(db, entity, row_id, column, **fields):
    row = db.get(entity, row_id)
    setattr(row, column, datetime.now(timezone.utc) - timedelta(seconds=30))
    for key, value in fields.items():
        setattr(row, key, value)
    db.commit()


@pytest.fixture
def delivery(monkeypatch):
    """Observe dispatch without calling an LLM, push provider or Redis."""
    from app.services import notify, push

    effects = SimpleNamespace(invocations=[], targets=[], pushes=[], notifications=[], events=[])
    invoke = cloud_agent.invoke_cloud_agents

    async def record_invocation(workspace_id, snapshot):
        effects.invocations.append(snapshot)
        await invoke(workspace_id, snapshot)

    async def record_target(workspace_id, snapshot, agent_name, depth):
        effects.targets.append((snapshot["source"], agent_name, depth))

    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", record_invocation)
    monkeypatch.setattr(cloud_agent, "_invoke_target", record_target)
    monkeypatch.setattr(push, "fanout_for_event", lambda workspace_id, snapshot: effects.pushes.append(snapshot))
    monkeypatch.setattr(notify, "_dispatch", effects.notifications.append)
    monkeypatch.setattr(agent_stream.cache, "publish_event",
                        lambda channel, value: effects.events.append((channel, json.loads(value))))
    return effects
