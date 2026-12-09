"""A person's room message answers before deferred routing asks the model."""
import asyncio
from threading import Event
from unittest.mock import AsyncMock, patch

import anyio
import httpx
import pytest
from sqlalchemy import select

from app.config import config
from app.models import CloudAgentConfig, EventRecord
from app.services import cloud_agent
from app.services.cloud_agent import invoke_cloud_agents as invoke_hosted
from tests.test_issues import two_members, _bearer  # noqa: F401
from tests.test_routing_choice import thread  # noqa: F401
from tests.test_visibility import no_push  # noqa: F401


@pytest.fixture
def router_on(monkeypatch, thread):
    monkeypatch.setattr(config, 'ROUTER_LLM_ENABLED', True)
    # A routing model is configured (the call itself is patched in each test).
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_MODEL', 'stub/decisions')
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_API_KEY', 'test-key')
    return thread


def send(client, ws, room, text='Publish this blog'):
    response = client.post('/v1/events', headers=_bearer('ann'), json={
        'network': ws['id'], 'type': 'workspace.message.posted', 'source': 'human:spoof',
        'target': f'channel/{room.name}', 'payload': {'content': text},
    })
    assert response.status_code == 200, response.text
    return response.json()['data']


def copies_of(db, event_id):
    return [r for r in db.execute(select(EventRecord)).scalars()
            if (r.metadata_ or {}).get('routing_assignment', {}).get('message_id') == event_id]


def test_send_answers_before_the_model_and_wakes_its_pick(client, workspace, router_on, db):
    async def pick(channel, event, *args, **kwargs):
        event.metadata['routing_decision'] = 'assign'
        return ['agent-beta']

    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name="agent-beta", provider="openai",
                            model="test-model", api_key="test-key"))
    db.commit()
    with patch('app.services.room_routing.route_with_llm', side_effect=pick) as model, \
            patch('app.services.cloud_agent.invoke_cloud_agents', new_callable=AsyncMock) as wake:
        data = send(client, workspace, router_on)
    # The answer came back with no agent woken and the routing still to do.
    assert data['metadata']['target_agents'] == ['__no_response__']
    assert set(data['metadata']['routing_deferred']['candidates']) == {'agent-alpha', 'agent-beta'}
    # The background task asked the model once and woke its pick by a hidden copy.
    assert model.call_count == 1
    original = db.get(EventRecord, data['id'])
    db.refresh(original)
    assert 'routing_deferred' not in original.metadata_
    assert original.metadata_['target_agents'] == ['__no_response__']
    [copy] = copies_of(db, data['id'])
    assert copy.metadata_['target_agents'] == ['agent-beta']
    assert copy.payload['content'] == 'Publish this blog'
    assert copy.source == 'human:ann@acme.test'
    assert [call.args[1]['id'] for call in wake.await_args_list if call.args[1]['id'] != data['id']] == [copy.id]


@pytest.mark.liveness
def test_deferred_routing_releases_the_request_worker_before_the_hosted_run(
    integration_app, workspace, router_on, db, monkeypatch,
):
    db.add(CloudAgentConfig(workspace_id=workspace["id"], agent_name="agent-beta", provider="openai",
                            model="test-model", api_key="test-key"))
    db.commit()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", invoke_hosted)
    monkeypatch.setattr("app.services.room_routing.route_with_llm", AsyncMock(return_value=["agent-beta"]))
    room_name = router_on.name

    async def check():
        limiter = anyio.to_thread.current_default_thread_limiter()
        original_tokens = limiter.total_tokens
        limiter.total_tokens = 1
        entered = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()
        routed = []

        def run_bot(_, snapshot):
            if snapshot["metadata"].get("target_agents") == ["agent-beta"]:
                routed.append(snapshot)
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10)

        monkeypatch.setattr(cloud_agent, "_run_cloud_invocation", run_bot)
        transport = httpx.ASGITransport(app=integration_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            post = asyncio.create_task(client.post("/v1/events", headers=_bearer("ann"), json={
                "network": workspace["id"], "type": "workspace.message.posted", "source": "human:spoof",
                "target": f"channel/{room_name}", "payload": {"content": "Publish this blog"},
            }))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                assert limiter.borrowed_tokens == 0
                assert not post.done()
                probe = await asyncio.wait_for(client.get("/v1/events/delivery-capabilities"), timeout=5)
                assert probe.status_code == 200
            finally:
                release.set()
                limiter.total_tokens = original_tokens
                response = await asyncio.wait_for(post, timeout=5)
            assert response.status_code == 200, response.text
            [assignment] = routed
            assert assignment["metadata"]["routing_assignment"]["message_id"] == response.json()["data"]["id"]

    asyncio.run(check())


def test_an_unclear_answer_becomes_the_senders_choice(client, workspace, router_on, db):
    async def unsure(channel, event, *args, **kwargs):
        event.metadata['routing_decision'] = 'ask'
        return []

    with patch('app.services.room_routing.route_with_llm', side_effect=unsure):
        data = send(client, workspace, router_on)
    original = db.get(EventRecord, data['id'])
    db.refresh(original)
    assert 'routing_deferred' not in original.metadata_
    assert original.metadata_['routing_choice']['status'] == 'pending'
    assert original.metadata_['routing_choice']['requester_email'] == 'ann@acme.test'
    assert copies_of(db, data['id']) == []


def test_stop_wakes_nobody(client, workspace, router_on, db):
    async def stop(channel, event, *args, **kwargs):
        event.metadata['routing_decision'] = 'stop'
        return []

    with patch('app.services.room_routing.route_with_llm', side_effect=stop):
        data = send(client, workspace, router_on, 'thanks all')
    original = db.get(EventRecord, data['id'])
    db.refresh(original)
    assert original.metadata_.get('routing_decision') == 'stop'
    assert 'routing_choice' not in original.metadata_
    assert copies_of(db, data['id']) == []


def test_no_model_configured_answers_at_once(client, workspace, router_on, db, monkeypatch):
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_MODEL', '')
    monkeypatch.setattr(config, 'MESSAGE_ROUTER_API_KEY', '')
    monkeypatch.setattr('app.services.router_model.get_router_api_key', lambda: '')
    data = send(client, workspace, router_on)
    assert 'routing_deferred' not in data['metadata']
    assert data['metadata']['routing_choice']['status'] == 'pending'


def test_a_mention_is_not_deferred(client, workspace, router_on, db):
    with patch('app.services.room_routing.route_with_llm') as model:
        data = send(client, workspace, router_on, '@agent-alpha publish this')
    assert model.call_count == 0
    assert data['metadata']['target_agents'] == ['agent-alpha']
    assert 'routing_deferred' not in data['metadata']
