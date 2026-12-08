# -*- coding: utf-8 -*-
"""Agent watches — bounded subscriptions that bring news back to the origin thread.

Cloud-agent invocation is recorded so the tests can verify the saved wake
and its target together with dispatch.
"""

import asyncio

import pytest
from sqlalchemy import select

import app.services.cloud_agent as cloud_agent
from app.boundary.watches import wake_watchers
from app.models import AgentWatch, EventRecord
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
# Watch follow-up
# ---------------------------------------------------------------------------

class TestNotify:
    @pytest.mark.parametrize("ingress", ["follow-up", "http"])
    def test_thread_watch_wakes_watcher_in_origin(self, client, workspace, setup, invoked, quiet_background, ingress):
        """Smoke: Watches.save, Watches.record_fire, WatchMessages.stage and WatchDelivery.dispatch persist and deliver one committed wake."""
        _create_watch(client, workspace, setup["origin"], "thread", setup["work"])
        if ingress == "http":
            event = _agent_event(setup["work"], content="All done.")
            response = client.post("/v1/events", json={
                key: event[key] for key in ("type", "source", "target", "payload", "metadata")
            } | {"network": workspace["id"]}, headers=_hdr(workspace))
            assert response.status_code == 200, response.text
        else:
            wake_watchers(workspace["id"], _agent_event(setup["work"], status_kind="completed"))

        wake = _events(client, workspace, setup["origin"])[0]
        assert wake["source"] == "system:watch"
        assert wake["metadata"]["target_agents"] == ["yumi"]
        assert wake["metadata"]["watch"]["subject_thread"] == setup["work"]
        assert wake["metadata"]["watch"]["kind"] == ("reply" if ingress == "http" else "completed")
        assert wake["metadata"]["cloud_agent_depth"] == 1
        content = wake["payload"]["content"]
        assert content.startswith("👀 Watch update")
        assert "agent-alpha" in content and "Sales report" in content
        assert ("All done." if ingress == "http" else "Report is ready.") in content
        assert "relay to Li Lei" in content

        # The assistant is invoked with the wake-up snapshot.
        assert [snapshot["id"] for _, snapshot in invoked if snapshot["source"] == "system:watch"] == [wake["id"]]

        db = TestingSessionLocal()
        try:
            w = db.execute(select(AgentWatch)).scalar_one()
            assert w.fires == 1 and w.status == "active" and w.last_fired_at is not None
        finally:
            db.close()

# ---------------------------------------------------------------------------
# Expiry sweep
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Yumi tools + context
# ---------------------------------------------------------------------------

class TestYumiTools:
    def test_watch_list_stop_via_tools(self, client, workspace, setup):
        """Cross-module smoke for Yumi's watch tools over WatchAccess.room and Watches.save, list_active and set_status; waits for Yumi."""
        from app.services.yumi import WorkspaceApi, execute_tool
        from tests.conftest import acting_api
        api = acting_api(workspace["id"])

        res = asyncio.run(execute_tool(api, "yumi", "watch_thread",
                                       {"thread": setup["work"], "note": "relay to Li Lei", "minutes": 45},
                                       channel_name=setup["origin"]))
        assert res["ok"], res
        assert res["watching"] == f"thread {setup['work']}" and "Armed" in res["note"]
        wid = res["watch_id"]

        res = asyncio.run(execute_tool(api, "yumi", "watch_agent",
                                       {"agent": "agent-alpha", "note": "any result"},
                                       channel_name=setup["origin"]))
        assert res["ok"], res

        # Refuses the current thread and outside-of-thread use.
        assert asyncio.run(execute_tool(api, "yumi", "watch_thread",
                                        {"thread": setup["origin"], "note": "x"},
                                        channel_name=setup["origin"]))["ok"] is False
        assert asyncio.run(execute_tool(api, "yumi", "watch_thread",
                                        {"thread": setup["work"], "note": "x"}))["ok"] is False

        res = asyncio.run(execute_tool(api, "yumi", "list_watches", {}))
        assert {w["subject"] for w in res["watches"]} == {setup["work"], "agent-alpha"}

        res = asyncio.run(execute_tool(api, "yumi", "stop_watch", {"watch_id": wid}))
        assert res["ok"] and res["status"] == "stopped"
        res = asyncio.run(execute_tool(api, "yumi", "list_watches", {}))
        assert [w["subject"] for w in res["watches"]] == ["agent-alpha"]

    def test_tools_are_advertised(self):
        from app.services.yumi import build_tools
        names = {t["function"]["name"] for t in build_tools()}
        assert {"watch_thread", "watch_agent", "list_watches", "stop_watch"} <= names

    def test_bridged_thread_context(self, client, workspace):
        """Cross-module smoke for the Yumi prompt's automated-Watch attribution; waits for the Yumi and thread-context move."""
        from app.services.yumi import WorkspaceApi, bridged_thread_context, thread_context
        assert bridged_thread_context("channel-abc") == ""
        assert bridged_thread_context(None) == ""
        block = bridged_thread_context("ext-lark-12345678-oc_1")
        assert "FRONT DESK" in block and "Feishu/Lark" in block and "watch_thread" in block
        assert "Slack" in bridged_thread_context("ext-slack-12345678-D0AAA")

        _join(client, workspace, "yumi")
        from tests.conftest import acting_api
        api = acting_api(workspace["id"])
        ch = _make_thread(client, workspace, "Plain", ["yumi"], master="yumi")
        # A watch wake-up is flagged as automated in the live thread block.
        ctx = asyncio.run(thread_context(api, ch, "system:watch", {}))
        assert "automated Watch update" in ctx
        ctx = asyncio.run(thread_context(api, ch, "human:raphael",
                                         {"sender_display_name": "Raphael"}))
        assert "talking with: Raphael" in ctx and "Watch update" not in ctx

    def test_system_sources_are_labelled_as_system(self):
        from app.services.cloud_agent import speaker_label
        assert speaker_label("system:watch", {}) == "system:watch"
        assert speaker_label("system:timer", {"sender_display_name": "x"}) == "system:timer"
        assert speaker_label("human:a", {"sender_display_name": "Raphael"}) == "Raphael"
