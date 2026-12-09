"""Two bots targeted by one message start concurrently, each on its own session (business/hosted_runs.py)."""

import asyncio
import uuid

import pytest

from app.models import CloudAgentConfig, WorkspaceMember
from app.services import cloud_agent


def _bot(db, ws, name="pixa"):
    db.add(WorkspaceMember(workspace_id=ws["id"], agent_name=name, agent_type="cloud:changbot", status="online"))
    db.add(CloudAgentConfig(id=str(uuid.uuid4()), workspace_id=ws["id"], agent_name=name, provider="changbot",
                            model="changbot", api_key="k"))
    db.commit()


def _event(room="channel/sales"):
    return {"id": "e1", "target": room, "source": "human:a@b.test", "payload": {"content": "@pixa hi"},
            "metadata": {"target_agents": ["pixa"]}}


@pytest.mark.liveness
@pytest.mark.postgres  # each target's own session sets PostgreSQL transaction timeouts
def test_two_targeted_bots_start_without_waiting_for_each_other(workspace, db, monkeypatch):
    _bot(db, workspace)
    _bot(db, workspace, "other")
    event = _event()
    event["metadata"]["target_agents"] = ["pixa", "other"]

    async def invoke():
        second_started = asyncio.Event()
        sessions = []

        async def run(session, _wid, _event, cfg, _depth, **_hooks):
            sessions.append(session)
            if cfg.agent_name == "other":
                second_started.set()
            else:
                await second_started.wait()

        monkeypatch.setattr(cloud_agent, "_invoke_single", run)
        await asyncio.wait_for(cloud_agent._invoke_cloud_agents(workspace["id"], event), timeout=1)
        assert len(sessions) == 2 and sessions[0] is not sessions[1]

    asyncio.run(invoke())
