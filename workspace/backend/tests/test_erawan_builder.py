"""Erawan Builder's door: the control plane opens a website job's thread and adds lines to it."""

import pytest

from app.config import config
from tests.conftest import acting_api

KEY = {"Authorization": "Bearer builder-key"}


@pytest.fixture
def builder(workspace, monkeypatch):
    acting_api(workspace["id"], "owner@team.test", "owner")
    monkeypatch.setattr(config, "ERAWAN_BUILDER_KEY", "builder-key")
    monkeypatch.setattr(config, "ERAWAN_BUILDER_WORKSPACE", workspace["slug"])
    monkeypatch.setattr(config, "ERAWAN_BUILDER_OWNER", "owner@team.test")
    # The workspace's starter agent stands in for Erawan Builder.
    monkeypatch.setattr(config, "ERAWAN_BUILDER_AGENT", "agent-alpha")
    return workspace


def test_the_key_is_the_door(client, builder, monkeypatch):
    body = {"job": 1, "title": "t", "text": "x"}
    assert client.post("/v1/erawan/builder/jobs", json=body).status_code == 401
    assert client.post("/v1/erawan/builder/jobs", json=body, headers={"Authorization": "Bearer nope"}).status_code == 401
    monkeypatch.setattr(config, "ERAWAN_BUILDER_KEY", "")
    assert client.post("/v1/erawan/builder/jobs", json=body, headers=KEY).status_code == 404


def test_the_workspace_is_named_by_slug_or_id(client, db, builder, monkeypatch):
    from app.routers import erawan_builder

    seen = []
    real = db.execute

    def spy(stmt, *a, **kw):
        seen.append(str(stmt))
        return real(stmt, *a, **kw)

    # A slug is never compared with the id column: Postgres refuses a non-UUID
    # there, which was a 500 on every job (SQLite here would let it pass).
    monkeypatch.setattr(db, "execute", spy)
    assert erawan_builder._workspace(db).id is not None
    assert "workspaces.id" not in seen[-1].split("WHERE", 1)[1]
    monkeypatch.setattr(config, "ERAWAN_BUILDER_WORKSPACE", str(builder["id"]))
    assert str(erawan_builder._workspace(db).id) == str(builder["id"])


def test_no_workspace_set_is_said_plainly(client, builder, monkeypatch):
    monkeypatch.setattr(config, "ERAWAN_BUILDER_WORKSPACE", "")
    r = client.post("/v1/erawan/builder/jobs", headers=KEY, json={"job": 1, "title": "t", "text": "x"})
    assert r.status_code == 503


def test_the_workers_and_whether_they_are_online(client, db, builder, monkeypatch):
    from app.models import WorkspaceMember

    q = "/v1/erawan/builder/workers?names=agent-alpha,ghost"
    assert client.get(q).status_code == 401
    assert client.get("/v1/erawan/builder/workers", headers=KEY).json() == {"workers": []}
    r = client.get(q, headers=KEY).json()
    assert [w["name"] for w in r["workers"]] == ["agent-alpha", "ghost"]
    assert r["workers"][1]["online"] is False
    from app.routers import network
    monkeypatch.setattr(network, "effective_agent_status", lambda m, now=None: "online")
    r = client.get(q, headers=KEY).json()
    assert r["workers"][0]["online"] is True and r["workers"][1]["online"] is False


def test_an_empty_answer_posts_nothing_for_erawan_builder_and_every_other_bot(workspace, db, monkeypatch):
    import asyncio
    import time
    from types import SimpleNamespace

    from app.services import cloud_agent, hermes_agent

    posted = []

    async def fake_run(target, text, session_key, event_id, notes):
        return ""

    async def fake_post(db_, ws, channel, agent, text, depth, **_k):
        posted.append((agent, text))

    monkeypatch.setattr(hermes_agent, "_run", fake_run)
    monkeypatch.setattr(cloud_agent, "_post_response", fake_post)
    monkeypatch.setattr(config, "ERAWAN_BUILDER_AGENT", "erawan-builder")
    event = {"id": "evt-1", "source": "openagents:builder-claude", "target": "channel/job-1", "metadata": {},
             "payload": {"content": "เว็บขึ้นแล้ว version 4"}, "timestamp": int(time.time() * 1000)}
    target = hermes_agent.RunTarget(root="https://hermes.test/v1", api_key="k")
    asyncio.run(hermes_agent.invoke_run_agent(db, workspace["id"], event, SimpleNamespace(agent_name="erawan-builder"), 0, target))
    assert posted == []
    # A run that completed with nothing to say is no reply (Pixel Team #72); it used to post "(… finished without a reply)".
    asyncio.run(hermes_agent.invoke_run_agent(db, workspace["id"], event, SimpleNamespace(agent_name="nok"), 0, target))
    assert posted == []
