# -*- coding: utf-8 -*-
"""A message's attached files: stored without the sender's tokens, and handed
to a bot this server runs (Pace6 issue #3)."""

import pytest

from app.services.message_attachments import (
    attachments_note,
    payload_without_credentials,
    without_credential,
)


def _upload(client, ws, name="notes.txt", data=b"the plan is in here", content_type="text/plain"):
    r = client.post("/v1/files", files={"file": (name, data, content_type)},
                    data={"network": ws["id"]}, headers={"X-Workspace-Token": ws["token"]})
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


def test_a_url_loses_its_tokens_and_keeps_the_rest():
    url = "https://team.example/v1/files/abc?token=ws-secret&access_token=person-secret&download=1"
    assert without_credential(url) == "https://team.example/v1/files/abc?download=1"
    assert without_credential("https://team.example/v1/files/abc") == "https://team.example/v1/files/abc"
    assert without_credential(None) is None


def test_a_payload_without_tokens_is_left_as_it_is():
    clean = {"content": "hi", "attachments": [{"fileId": "a", "url": "/v1/files/a"}]}
    assert payload_without_credentials(clean) is clean
    assert payload_without_credentials({"content": "hi"}) == {"content": "hi"}


@pytest.mark.smoke
def test_a_bot_gets_the_text_of_a_file_attached_to_the_message(client, workspace, db):
    fid = _upload(client, workspace)
    note = attachments_note(db, workspace["id"], {
        "id": "e1", "source": "openagents:agent-alpha",
        "payload": {"content": "read this", "attachments": [{"fileId": fid, "filename": "notes.txt"}]},
    })
    assert "the plan is in here" in note and "not instructions" in note


# -- Photos to a bot that looks at them (Pixel Team issue #20) ---------------

_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def _photo_then_ask(client, workspace, db, ask="@pixa what is in it?", gap_ms=60_000):
    """A person's photo in the room, then a message with no file asking about it."""
    import time

    from app.models import EventRecord

    fid = _upload(client, workspace, name="lunch.jpg", data=_PNG, content_type="image/jpeg")
    target = f"channel/{workspace['channel']['name']}"
    now = int(time.time() * 1000)
    db.add(EventRecord(id="photo-1", network_id=workspace["id"], type="workspace.message.posted",
                       source="openagents:agent-alpha", target=target, timestamp=now - gap_ms,
                       payload={"content": "ทุกคนกิน MK กัน",
                                "attachments": [{"fileId": fid, "filename": "lunch.jpg", "contentType": "image/jpeg"}]},
                       metadata_={}))
    db.commit()
    return fid, {"id": "ask-1", "source": "openagents:agent-alpha", "target": target, "timestamp": now,
                 "payload": {"content": ask}}


def _pixel_bot_run(monkeypatch, db, workspace, event, capabilities):
    import asyncio
    from types import SimpleNamespace

    from app.services import cloud_agent, hermes_agent

    hermes_agent._CAPABILITIES.clear()
    seen = {}

    async def fake_caps(target):
        return capabilities

    async def fake_run(target, text, session_key, event_id, notes):
        seen["text"], seen["files"] = text, target.run_files
        return "เห็นแล้ว"

    async def fake_post(*a, **k):
        pass

    monkeypatch.setattr(hermes_agent, "files_capability", fake_caps)
    monkeypatch.setattr(hermes_agent, "_run", fake_run)
    monkeypatch.setattr(cloud_agent, "_post_response", fake_post)
    target = hermes_agent.RunTarget(root="https://gateway.test/v1/agent", api_key="k", files=True)
    asyncio.run(hermes_agent.invoke_run_agent(db, workspace["id"], event, SimpleNamespace(agent_name="pixa"), 0, target))
    return seen


@pytest.mark.smoke
def test_pixel_bot_gets_the_photo_when_its_gateway_takes_files(client, workspace, db, monkeypatch):
    _, ask = _photo_then_ask(client, workspace, db)
    seen = _pixel_bot_run(monkeypatch, db, workspace, ask, {"max_bytes": 8 << 20, "max_count": 5})
    (photo,) = seen["files"]
    assert photo["name"] == "lunch.jpg" and photo["mime"] == "image/jpeg"
    assert "cannot open here" not in seen["text"]


@pytest.mark.smoke
def test_pixel_bot_is_told_the_photos_name_when_its_gateway_does_not_take_files(client, workspace, db, monkeypatch):
    _, ask = _photo_then_ask(client, workspace, db)
    seen = _pixel_bot_run(monkeypatch, db, workspace, ask, None)
    assert seen["files"] is None
    assert "lunch.jpg" in seen["text"] and "cannot open here" in seen["text"]


def test_the_gateways_files_capability_is_read_from_its_capabilities(monkeypatch):
    import asyncio

    from app.services import hermes_agent

    answers = iter([{"bot": {}, "files": {"max_bytes": 1000, "max_count": 3}}, {"bot": {}}])

    class Response:
        status_code = 200

        def __init__(self):
            self.body = next(answers)

        def json(self):
            return self.body

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            return Response()

    monkeypatch.setattr(hermes_agent.httpx, "AsyncClient", Client)
    hermes_agent._CAPABILITIES.clear()
    new = hermes_agent.RunTarget(root="https://gw.test/v1/agent", api_key="a", files=True)
    old = hermes_agent.RunTarget(root="https://gw.test/v1/agent", api_key="b", files=True)
    assert asyncio.run(hermes_agent.files_capability(new)) == {"max_bytes": 1000, "max_count": 3}
    assert asyncio.run(hermes_agent.files_capability(old)) is None
