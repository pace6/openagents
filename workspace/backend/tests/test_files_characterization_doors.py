"""Production callers that combine Files attachments and the hosted runtime or assistant notes."""

import base64
import time

import pytest
from sqlalchemy import select

from app.models import CloudAgentConfig, EventRecord
from app.services import cloud_agent, hermes_agent, push
from app.services.changbot_agent import CHANGBOT_PROVIDER
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.files_helpers import add_file, outside_world, store  # noqa: F401
from tests.test_assistant_notes import _agent, _inbox, _note, scene  # noqa: F401

# The hosted wake and the device push decide live in the assistant-note case;
# scene replaces them, so the real ones are put back (outside_world replaces the push transport).
_INVOKE_CLOUD_AGENTS = cloud_agent.invoke_cloud_agents
_FANOUT_FOR_EVENT = push.fanout_for_event


@pytest.fixture
def live_scene(scene, monkeypatch):
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", _INVOKE_CLOUD_AGENTS)
    monkeypatch.setattr(push, "fanout_for_event", _FANOUT_FOR_EVENT)
    return scene


pytestmark = pytest.mark.smoke

SOMEONE = "human:someone@pace6.tech"


# ---------------------------------------------------------------------------
# Message attachments, through the callers that run in production
# ---------------------------------------------------------------------------

def _six(db, ws, store, sender):
    """Six attached files: the third is someone else's private file, the sixth readable."""
    ids = []
    for i in range(6):
        visibility, owner = ("private", SOMEONE) if i == 2 else ("public", sender)
        ids.append(add_file(db, ws, store, f"n{i}.md", owner, visibility, data=f"text {i}".encode()))
    return ids


def _message(ws, source, files, *, target=None, bots=()):
    target = target or f"channel/{ws['channel']['name']}"
    return {"id": f"m-{time.time_ns()}", "type": "workspace.message.posted", "source": source, "target": target,
            "timestamp": int(time.time() * 1000), "visibility": "channel",
            "payload": {"content": "see these", "attachments": [{"fileId": f, "filename": f"sent-{i}.md"}
                                                               for i, f in enumerate(files)]},
            "metadata": {"target_agents": list(bots)}}


def _texts_in(note):
    return [line for line in note.splitlines() if line.startswith("--- ")]


def test_a_chat_bots_run_takes_the_first_five_attached_then_drops_what_the_sender_cannot_read(
        db, workspace, store, sign_in, monkeypatch):
    sign_in(workspace, "mia")
    files = _six(db, workspace, store, "human:mia@issue.test")
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name="helper", provider="openai",
                            model="test-model", api_key="test-key"))
    db.commit()
    asked = []

    async def completion(**kwargs):
        asked.append(kwargs["messages"])
        return "NO_REPLY"

    monkeypatch.setattr(cloud_agent, "chat_completion", completion)
    cloud_agent._run_cloud_invocation(workspace["id"], _message(workspace, "human:mia@issue.test", files,
                                                                bots=["helper"]))
    (messages,) = asked
    note = messages[-1]["content"]
    assert note.startswith("see these\n\nFiles attached to the message addressed to you.")
    # The unreadable third is dropped after the first five are taken, so the sixth never comes in.
    assert _texts_in(note) == [f"--- sent-{i}.md (text/markdown) ---" for i in (0, 1, 3, 4)]


def test_a_pixel_bots_run_gets_the_first_five_readable_files_and_their_note(
        db, workspace, store, sign_in, monkeypatch):
    sign_in(workspace, "mia")
    texts = _six(db, workspace, store, "human:mia@issue.test")
    photo = add_file(db, workspace, store, "lunch.png", "human:mia@issue.test", "public", data=b"\x89PNGxx",
                     content_type="image/png")
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name="pixa", provider=CHANGBOT_PROVIDER,
                            model="pixelbot", api_key="test-only"))
    db.commit()
    runs = []

    # The gateway's answers: it takes files, and nothing else is asked of it.
    async def gateway_capabilities(target):
        return {}

    async def takes_files(target):
        return {"max_bytes": 1024, "max_count": 5}

    async def run(target, text, session_key, event_id, notes):
        runs.append((text, target.run_files))
        return "NO_REPLY"

    monkeypatch.setattr(hermes_agent, "capabilities", gateway_capabilities)
    monkeypatch.setattr(hermes_agent, "files_capability", takes_files)
    monkeypatch.setattr(hermes_agent, "_run", run)
    cloud_agent._run_cloud_invocation(workspace["id"], _message(
        workspace, "human:mia@issue.test", [photo, *texts], bots=["pixa"]))
    ((text, sent),) = runs
    assert [(f["name"], base64.b64decode(f["data"])) for f in sent] == [("sent-0.md", b"\x89PNGxx")]
    # The photo went with the run; texts 0, 1 and 3 are read, the unreadable is dropped
    # inside the first five, and the fifth and sixth texts are past the limit.
    assert [line for line in text.splitlines() if line.startswith("--- ")] == [
        f"--- sent-{i}.md (text/markdown) ---" for i in (1, 2, 4)]


# ---------------------------------------------------------------------------
# An assistant note's reply: its owner must open every attachment
# ---------------------------------------------------------------------------

def test_an_assistant_note_reply_needs_attachments_its_owner_may_open(live_scene, client, db, store):
    scene = live_scene
    assert _note(client, scene).status_code == 200
    (note,) = _inbox(client, scene)
    theirs = add_file(db, {"id": scene.wid}, store, "theirs.md", "human:viewer@demo.test", "private")
    trashed = add_file(db, {"id": scene.wid}, store, "old.md", "human:owner@demo.test", "public", status="deleted")
    mine = add_file(db, {"id": scene.wid}, store, "mine.md", "human:owner@demo.test", "private")

    def reply(*file_ids):
        return client.post("/v1/events", headers=_agent(scene), json={
            "network": scene.wid, "type": "workspace.message.posted", "source": "openagents:connector",
            "target": note["target"], "payload": {"content": "here", "message_type": "chat",
                                                  "attachments": [{"fileId": f} for f in file_ids]}})

    for refused in ((mine, theirs), (trashed,), ("no-such-file",)):
        answer = reply(*refused)
        assert (answer.status_code, answer.json()) == (403, {"detail": "The recipient cannot open an attachment"})
    db.expire_all()
    assert db.scalars(select(EventRecord).where(EventRecord.target == "human:owner@demo.test")).all() == []
    delivered = reply(mine)
    assert delivered.status_code == 200, delivered.text
    assert delivered.json()["data"]["target"] == "human:owner@demo.test"
