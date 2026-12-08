# -*- coding: utf-8 -*-
"""Agent watches — bounded subscriptions that bring news back to the origin thread.

Cloud-agent invocation is recorded so the tests can verify the saved wake
and its target together with dispatch.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

import app.services.cloud_agent as cloud_agent
from app.models import AgentWatch
from tests.conftest import TestingSessionLocal


@pytest.fixture
def invoked(monkeypatch):
    """Record cloud-agent invocations instead of running an LLM."""
    calls = []

    async def fake_invoke(workspace_id, snapshot):
        calls.append((workspace_id, snapshot))

    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", fake_invoke)
    return calls


@pytest.fixture
def quiet_background(monkeypatch):
    """Stub the other post-event hooks that need a real DATABASE_URL."""
    import app.services.integrations as integrations
    import app.services.push as push
    import app.services.workflow as workflow

    def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(push, "fanout_for_event", noop)
    monkeypatch.setattr(workflow, "advance_workflow", noop)
    monkeypatch.setattr(integrations, "relay_for_event", noop)


def _hdr(ws):
    return {"X-Workspace-Token": ws["token"]}


def _make_thread(client, ws, title, participants, master=None):
    payload = {"title": title, "participants": participants}
    if master:
        payload["master"] = master
    r = client.post("/v1/events", json={
        "type": "network.channel.create", "source": "human:raphael", "target": "core",
        "payload": payload, "metadata": {}, "network": ws["id"],
    }, headers=_hdr(ws))
    assert r.status_code == 200, r.text
    return r.json()["data"]["metadata"]["channel_name"]


def _join(client, ws, name):
    r = client.post("/v1/join", json={
        "agent_name": name, "token": ws["token"], "network": ws["id"], "agent_type": "claude",
    })
    assert r.status_code == 200, r.text


def _events(client, ws, ch, limit=10):
    r = client.get(
        f"/v1/events?network={ws['id']}&channel={ch}&type=workspace.message.posted"
        f"&sort=desc&limit={limit}", headers=_hdr(ws),
    )
    d = r.json()["data"]
    return d if isinstance(d, list) else d.get("events", [])


def _create_watch(client, ws, origin, kind, subject, watcher="yumi", **extra):
    body = {"network": ws["id"], "source": f"openagents:{watcher}", "channel": origin,
            "subject_kind": kind, "subject": subject, "note": "relay to Li Lei", **extra}
    return client.post("/v1/watches", json=body, headers=_hdr(ws))


def _agent_event(ch, sender="agent-alpha", content="Report is ready.", **meta):
    return {
        "id": "evt-1", "type": "workspace.message.posted",
        "source": f"openagents:{sender}", "target": f"channel/{ch}",
        "payload": {"content": content, "message_type": "chat"},
        "metadata": meta, "timestamp": 1,
    }


@pytest.fixture
def setup(client, workspace):
    """Two threads: origin (yumi + human) and work (agent-alpha)."""
    _join(client, workspace, "yumi")
    origin = _make_thread(client, workspace, "Feishu: Li Lei", ["yumi"], master="yumi")
    work = _make_thread(client, workspace, "Sales report", ["agent-alpha"], master="agent-alpha")
    return {"origin": origin, "work": work}


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------

class TestApi:
    def test_create_list_stop(self, client, workspace, setup):
        r = _create_watch(client, workspace, setup["origin"], "thread", setup["work"], minutes=30)
        assert r.status_code == 200, r.text
        w = r.json()["data"]["watch"]
        assert w["status"] == "active" and w["fires"] == 0 and w["max_fires"] == 10
        exp = datetime.fromisoformat(w["expires_at"])
        assert timedelta(minutes=29) < exp - datetime.now(timezone.utc) < timedelta(minutes=31)

        r = client.get("/v1/watches", params={"network": workspace["id"], "source": "openagents:yumi"},
                       headers=_hdr(workspace))
        assert [x["id"] for x in r.json()["data"]["watches"]] == [w["id"]]

        r = client.delete(f"/v1/watches/{w['id']}", params={"network": workspace["id"]},
                          headers=_hdr(workspace))
        assert r.status_code == 200 and r.json()["data"]["status"] == "stopped"
        r = client.get("/v1/watches", params={"network": workspace["id"]}, headers=_hdr(workspace))
        assert r.json()["data"]["watches"] == []



class TestNotify:
    def test_thread_watch_wakes_watcher_in_origin(self, client, workspace, setup, invoked, quiet_background):
        """Smoke: Watches.save, Watches.record_fire, WatchMessages.stage and WatchDelivery.dispatch persist and deliver one committed wake."""
        _create_watch(client, workspace, setup["origin"], "thread", setup["work"])
        event = _agent_event(setup["work"], content="All done.")
        response = client.post("/v1/events", json={
            key: event[key] for key in ("type", "source", "target", "payload", "metadata")
        } | {"network": workspace["id"]}, headers=_hdr(workspace))
        assert response.status_code == 200, response.text

        wake = _events(client, workspace, setup["origin"])[0]
        assert wake["source"] == "system:watch"
        assert wake["metadata"]["target_agents"] == ["yumi"]
        assert wake["metadata"]["watch"]["subject_thread"] == setup["work"]
        assert wake["metadata"]["watch"]["kind"] == "reply"
        assert wake["metadata"]["cloud_agent_depth"] == 1
        content = wake["payload"]["content"]
        assert content.startswith("👀 Watch update")
        assert "agent-alpha" in content and "Sales report" in content
        assert "All done." in content
        assert "relay to Li Lei" in content

        # The assistant is invoked with the wake-up snapshot.
        assert [snapshot["id"] for _, snapshot in invoked if snapshot["source"] == "system:watch"] == [wake["id"]]

        db = TestingSessionLocal()
        try:
            w = db.execute(select(AgentWatch)).scalar_one()
            assert w.fires == 1 and w.status == "active" and w.last_fired_at is not None
        finally:
            db.close()


class TestYumiTools:
    def test_tools_are_advertised(self):
        from app.services.yumi import build_tools
        names = {t["function"]["name"] for t in build_tools()}
        assert {"watch_thread", "watch_agent", "list_watches", "stop_watch"} <= names

    def test_system_sources_are_labelled_as_system(self):
        from app.services.cloud_agent import speaker_label
        assert speaker_label("system:watch", {}) == "system:watch"
        assert speaker_label("system:timer", {"sender_display_name": "x"}) == "system:timer"
        assert speaker_label("human:a", {"sender_display_name": "Raphael"}) == "Raphael"
