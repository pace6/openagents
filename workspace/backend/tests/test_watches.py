# -*- coding: utf-8 -*-
"""Agent watches — bounded subscriptions that bring news back to the origin thread.

"""

from datetime import datetime, timedelta, timezone

import pytest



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


def _create_watch(client, ws, origin, kind, subject, watcher="yumi", **extra):
    body = {"network": ws["id"], "source": f"openagents:{watcher}", "channel": origin,
            "subject_kind": kind, "subject": subject, "note": "relay to Li Lei", **extra}
    return client.post("/v1/watches", json=body, headers=_hdr(ws))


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
