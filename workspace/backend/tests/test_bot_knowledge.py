"""Hosted wake happy path with Knowledge context."""

import asyncio
import time
import uuid
from types import SimpleNamespace

import pytest

from app.models import KnowledgeBody, KnowledgeEntry, WorkspaceMember

OWNER = "somchai@team.test"


def _bot(db, ws, name="nok", owner=OWNER):
    db.add(WorkspaceMember(workspace_id=ws["id"], agent_name=name, owner_email=owner, status="online"))
    db.commit()


def _entry(db, ws, title, text, visibility="public", owner=None):
    entry_id = str(uuid.uuid4())
    db.add(KnowledgeEntry(id=entry_id, workspace_id=ws["id"], slug=entry_id, title=title,
                          created_by=owner or "human:someone@team.test", owner=owner, visibility=visibility))
    db.flush()
    db.add(KnowledgeBody(entry_id=entry_id, content=text))
    db.commit()
    return entry_id


@pytest.mark.smoke
def test_a_pixel_bot_or_hermes_run_carries_it(workspace, db, monkeypatch):
    from app.services import cloud_agent, hermes_agent

    _bot(db, workspace)
    _entry(db, workspace, "นโยบายคืนเงิน", "คืนเงินได้ภายใน 14 วัน")
    sent = []

    async def fake_run(target, text, session_key, event_id, notes):
        sent.append(text)
        return "ได้ครับ"

    async def fake_post(*_a, **_k):
        return None

    monkeypatch.setattr(hermes_agent, "_run", fake_run)
    monkeypatch.setattr(cloud_agent, "_post_response", fake_post)
    event = {"id": "evt-1", "source": f"human:{OWNER}", "target": "channel/general", "metadata": {},
             "payload": {"content": "@nok คืนเงินได้กี่วัน"}, "timestamp": int(time.time() * 1000)}
    target = hermes_agent.RunTarget(root="https://hermes.test/v1", api_key="k")
    asyncio.run(hermes_agent.invoke_run_agent(db, workspace["id"], event, SimpleNamespace(agent_name="nok"), 0, target))
    (text,) = sent
    assert "14 วัน" in text
    assert text.rstrip().endswith("@nok คืนเงินได้กี่วัน")
