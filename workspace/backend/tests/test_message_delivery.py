"""Final-answer retry receipts must not route or notify twice."""
import json
import uuid
import pytest
from unittest.mock import patch
from sqlalchemy import select
from openagents.core.onm_events import Event
from app.models import Channel, EventRecord, Workspace, WorkspaceMember


@pytest.fixture(autouse=True)
def no_external_agent_invocation(monkeypatch):
    # Keep routing assertions in-process; cloud execution opens its own live DB.
    async def ignore(*args, **kwargs):
        pass
    monkeypatch.setattr('app.services.cloud_agent.invoke_cloud_agents', ignore)


def message(workspace, **changes):
    return {
        'type': 'workspace.message.posted', 'source': 'openagents:agent-alpha',
        'target': 'channel/' + workspace['channel']['name'],
        'payload': {'content': 'Complete answer', 'message_type': 'chat'},
        'metadata': {'status_kind': 'completed', 'target_agents': ['__no_response__']},
        'network': workspace['id'], 'idempotency_key': str(uuid.uuid4()), **changes,
    }


def test_retry_returns_original_receipt_without_side_effects(client, workspace, db):
    body = message(workspace)
    headers = {'X-Workspace-Token': workspace['token']}
    with patch('app.services.push.fanout_for_event') as push:
        first = client.post('/v1/events', json=body, headers=headers)
        second = client.post('/v1/events', json=body, headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json()['data'] == second.json()['data']
    assert push.call_count == 1
    records = db.execute(select(EventRecord).where(EventRecord.id == first.json()['data']['id'])).scalars().all()
    assert len(records) == 1


def test_changed_payload_or_target_cannot_reuse_key(client, workspace):
    body = message(workspace)
    headers = {'X-Workspace-Token': workspace['token']}
    assert client.post('/v1/events', json=body, headers=headers).status_code == 200
    changed = {**body, 'payload': {'content': 'different'}}
    assert client.post('/v1/events', json=changed, headers=headers).status_code == 409
    changed = {**body, 'target': 'channel/another-channel'}
    assert client.post('/v1/events', json=changed, headers=headers).status_code == 409


def test_retry_requires_authentication(client, workspace):
    body = message(workspace)
    assert client.post('/v1/events', json=body, headers={'X-Workspace-Token': workspace['token']}).status_code == 200
    assert client.post('/v1/events', json=body, headers={'X-Workspace-Token': 'invalid'}).status_code == 401


def test_new_session_can_recover_receipt_but_revoked_session_cannot(client, workspace, db):
    member = db.get(WorkspaceMember, (workspace['id'], 'agent-alpha'))
    if member is None:
        member = WorkspaceMember(workspace_id=workspace['id'], agent_name='agent-alpha', agent_type='claude')
        db.add(member)
    member.session_id = 'old-session'; db.commit()
    body = message(workspace)
    body['metadata']['session_id'] = 'old-session'
    headers = {'X-Workspace-Token': workspace['token']}
    first = client.post('/v1/events', json=body, headers=headers)
    assert first.status_code == 200
    db.refresh(member); member.session_id = 'new-session'; db.commit()
    assert client.post('/v1/events', json=body, headers=headers).status_code == 401
    body['metadata']['session_id'] = 'new-session'
    second = client.post('/v1/events', json=body, headers=headers)
    assert second.status_code == 200
    assert second.json()['data']['id'] == first.json()['data']['id']


def test_key_scoped_to_sender_and_unkeyed_messages_remain_distinct(client, workspace):
    body = message(workspace)
    headers = {'X-Workspace-Token': workspace['token']}
    first = client.post('/v1/events', json=body, headers=headers).json()['data']['id']
    body['source'] = 'openagents:agent-beta'
    second = client.post('/v1/events', json=body, headers=headers).json()['data']['id']
    assert first != second
    del body['idempotency_key']
    third = client.post('/v1/events', json=body, headers=headers).json()['data']['id']
    fourth = client.post('/v1/events', json=body, headers=headers).json()['data']['id']
    assert third != fourth


def test_capability_and_invalid_key(client, workspace):
    assert client.get('/v1/events/delivery-capabilities').json()['data']['idempotent_messages'] is True
    body = message(workspace, idempotency_key='not-a-uuid')
    assert client.post('/v1/events', json=body, headers={'X-Workspace-Token': workspace['token']}).status_code == 422


@pytest.mark.parametrize("direct", [False, True])
def test_post_receipt_has_the_existing_shape_and_delivery_gets_visibility(client, workspace, direct):
    visibility = "direct" if direct else "channel"
    body = message(workspace, visibility=visibility)
    if direct:
        body["target"] = "human:recipient@example.test"
    headers = {"X-Workspace-Token": workspace["token"]}

    with patch("app.cache.publish_event") as publish, patch("app.services.push.fanout_for_event") as push:
        first = client.post("/v1/events", json=body, headers=headers)
        retry = client.post("/v1/events", json=body, headers=headers)

    assert first.status_code == retry.status_code == 200
    receipt = first.json()["data"]
    assert retry.json()["data"] == receipt
    assert set(receipt) == {"id", "type", "source", "target", "payload", "metadata", "timestamp"}
    assert receipt["target"] == body["target"]
    feed = [
        json.loads(call.args[1]) for call in publish.call_args_list
        if call.args[0] == f"ws:{workspace['id']}:events"
    ]
    assert feed == [{**receipt, "visibility": visibility}]
    push.assert_called_once_with(workspace["id"], feed[0])


def test_unkeyed_stale_agent_post_leaves_no_message_or_delivery(client, workspace, db):
    member = db.get(WorkspaceMember, (workspace["id"], "agent-alpha"))
    member.session_id = "current"
    db.commit()
    body = message(workspace, metadata={"session_id": "replaced"})
    del body["idempotency_key"]

    with patch("app.cache.publish_event") as publish, patch("app.services.push.fanout_for_event") as push:
        response = client.post("/v1/events", json=body, headers={"X-Workspace-Token": workspace["token"]})
    assert response.status_code == 401
    assert response.json()["message"].startswith("session_revoked:")
    assert db.scalars(select(EventRecord).where(EventRecord.source == body["source"],
                                                EventRecord.type == body["type"])).all() == []
    publish.assert_not_called()
    push.assert_not_called()


def test_http_post_and_receipt_retry_append_once(client, workspace, monkeypatch):
    from app.infrastructure.postgres.conversations import PostgresMessages

    append = PostgresMessages.append
    appended = []

    def observe_append(self, item):
        appended.append(item.id)
        return append(self, item)

    monkeypatch.setattr(PostgresMessages, "append", observe_append)
    body = message(workspace)
    headers = {"X-Workspace-Token": workspace["token"]}
    first = client.post("/v1/events", json=body, headers=headers)
    retry = client.post("/v1/events", json=body, headers=headers)

    assert first.status_code == retry.status_code == 200
    assert appended == [first.json()["data"]["id"]]


def test_legacy_emitter_commits_its_callers_writes_without_rest_delivery(workspace, db):
    from app.database import SessionLocal
    from app.routers.network import _emit_event_blocking

    space = db.get(Workspace, workspace["id"])
    room = db.scalars(select(Channel).where(Channel.workspace_id == space.id,
                                           Channel.name == workspace["channel"]["name"])).one()
    room.title = "Caller-owned state"
    body = message(workspace)
    # The save timestamp must honor a caller's later timestamp.
    post = Event(type=body["type"], source=body["source"], target=body["target"],
                 payload=body["payload"], metadata=body["metadata"], timestamp=4_000_000_000_000)
    with patch("app.cache.publish_event") as publish, patch("app.services.push.fanout_for_event") as push:
        receipt = _emit_event_blocking(post, space, db, token=workspace["token"])
    assert receipt.id == post.id
    with SessionLocal() as verify:
        assert verify.get(EventRecord, post.id).timestamp == 4_000_000_000_000
        saved_room = verify.get(Channel, room.id)
        assert saved_room.title == "Caller-owned state"
        assert saved_room.last_event_at == 4_000_000_000_000
    assert all(call.args[0] != f"ws:{workspace['id']}:events" for call in publish.call_args_list)
    push.assert_not_called()
