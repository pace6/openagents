"""Cloud reply lock waits must not freeze the HTTP event loop."""

import asyncio
import threading

from app.services import cloud_agent


def test_event_request_session_released_before_cloud_background_task(client, workspace, monkeypatch):
    from app.database import get_db
    from app.main import app
    from tests.conftest import TestingSessionLocal

    state = {"closed": False}
    observed = []

    def request_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()
            state["closed"] = True

    async def cloud_background(*args):
        observed.append(state["closed"])

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", cloud_background)
    for path in (
        "app.services.push.fanout_for_event", "app.services.workflow.advance_workflow",
        "app.services.integrations.relay_for_event", "app.read_composition.WatchFollowUpRunner.wake_watchers",
    ):
        monkeypatch.setattr(path, lambda *args, **kwargs: None)
    response = client.post("/v1/events", headers={"X-Workspace-Token": workspace["token"]}, json={
        "network": workspace["id"], "type": "workspace.message.posted",
        "source": "human:user1", "target": "channel/" + workspace["channel"]["name"],
        "payload": {"content": "Hello"},
    })
    assert response.status_code == 200
    assert observed == [True], "Request transaction survived into the slow background task"


def test_recursive_handoffs_do_not_requeue_onto_full_worker_pool(monkeypatch):
    owners = []

    async def invocation(workspace_id, event_data):
        owners.append((workspace_id, threading.get_ident()))
        if not event_data.get("child"):
            await asyncio.wait_for(
                cloud_agent.invoke_cloud_agents(workspace_id, {"child": True}), timeout=1,
            )

    monkeypatch.setattr(cloud_agent, "_invoke_cloud_agents", invocation)

    async def exercise():
        await asyncio.gather(
            cloud_agent.invoke_cloud_agents("first", {}),
            cloud_agent.invoke_cloud_agents("second", {}),
        )

    asyncio.run(exercise())
    assert len(owners) == 4
    for workspace_id in ("first", "second"):
        assert len({owner for workspace, owner in owners if workspace == workspace_id}) == 1
