"""Final-answer retry receipts must not route or notify twice."""
import asyncio
from dataclasses import replace
import json
import uuid
import pytest
from unittest.mock import patch
from sqlalchemy import select
from openagents.core.onm_events import Event
from app.models import Channel, EventRecord, NotificationRecord, Workspace, WorkspaceMember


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


def test_http_post_and_receipt_retry_append_once(client, workspace, observed_appends):
    body = message(workspace)
    headers = {"X-Workspace-Token": workspace["token"]}
    first = client.post("/v1/events", json=body, headers=headers)
    retry = client.post("/v1/events", json=body, headers=headers)

    assert first.status_code == retry.status_code == 200
    assert observed_appends == [first.json()["data"]["id"]]


@pytest.mark.parametrize("visibility", ["network", "direct"])
def test_workspace_broadcast_preserves_receipt_and_agent_inboxes(client, workspace, db, visibility, monkeypatch):
    from app.business.room_messages import RoomMessages, WorkspaceAddress

    addresses = []
    post_message = RoomMessages.post_message

    async def record_address(self, message, key=None):
        addresses.append(message.target)
        return await post_message(self, message, key)

    monkeypatch.setattr(RoomMessages, "post_message", record_address)
    headers = {"X-Workspace-Token": workspace["token"]}
    assert client.post("/v1/join", headers=headers, json={
        "agent_name": "agent-beta", "token": workspace["token"], "network": workspace["id"],
    }).status_code == 200
    body = message(workspace, source="human:sender", target="core", visibility=visibility, metadata={})
    first = client.post("/v1/events", headers=headers, json=body)
    retry = client.post("/v1/events", headers=headers, json=body)
    conflict = client.post("/v1/events", headers=headers, json={**body, "payload": {"content": "Different"}})

    assert first.status_code == retry.status_code == 200
    receipt = first.json()["data"]
    assert retry.json()["data"] == receipt
    assert conflict.status_code == 409
    assert receipt["target"] == "core"
    assert "target_agents" not in receipt["metadata"]
    stored = db.get(EventRecord, receipt["id"])
    assert (stored.target, stored.visibility) == ("core", visibility)
    assert addresses == ["core"] * 3
    assert all(isinstance(address, WorkspaceAddress) for address in addresses)
    for name in ("agent-alpha", "agent-beta"):
        poll = client.get("/v1/events", params={
            "network": workspace["id"], "type": body["type"], "target_agents": name,
        }, headers=headers)
        assert poll.status_code == 200
        assert any(row["id"] == receipt["id"] for row in poll.json()["data"]["events"])


def test_parent_commits_its_writes_with_the_staged_post_without_rest_delivery(workspace, db, observed_appends):
    from app.database import SessionLocal
    from app.services.message_staging import try_stage_message_blocking

    space = db.get(Workspace, workspace["id"])
    room = db.scalars(select(Channel).where(Channel.workspace_id == space.id,
                                           Channel.name == workspace["channel"]["name"])).one()
    room.title = "Caller-owned state"
    body = message(workspace)
    # The save timestamp must honor a caller's later timestamp.
    post = Event(type=body["type"], source=body["source"], target=body["target"],
                 payload=body["payload"], metadata=body["metadata"], timestamp=4_000_000_000_000)
    with patch("app.cache.publish_event") as publish, patch("app.services.push.fanout_for_event") as push:
        receipt = try_stage_message_blocking(post, space, db, token=workspace["token"])
        with SessionLocal() as verify:
            assert verify.get(EventRecord, post.id) is None
        db.commit()
    assert receipt.id == post.id
    assert observed_appends == [post.id]
    with SessionLocal() as verify:
        assert verify.get(EventRecord, post.id).timestamp == 4_000_000_000_000
        saved_room = verify.get(Channel, room.id)
        assert saved_room.title == "Caller-owned state"
        assert saved_room.last_event_at == 4_000_000_000_000
    assert all(call.args[0] != f"ws:{workspace['id']}:events" for call in publish.call_args_list)
    push.assert_not_called()


def test_cloud_response_appends_once(workspace, db, monkeypatch, observed_appends):
    from app.services import cloud_agent, push

    snapshots = []
    monkeypatch.setattr(push, "fanout_for_event", lambda _, snapshot: snapshots.append(snapshot))
    monkeypatch.setattr(cloud_agent._followup_executor, "submit", lambda *args: None)
    asyncio.run(cloud_agent._post_response(
        db, workspace["id"], f"channel/{workspace['channel']['name']}",
        "agent-alpha", "Answer from the cloud", depth=0, explicit_targets=[],
    ))
    snapshot, = snapshots
    assert observed_appends == [snapshot["id"]]
    assert db.get(EventRecord, snapshot["id"]).payload["content"] == "Answer from the cloud"


def test_cloud_reply_to_workspace_address_preserves_direct_visibility(workspace, db, monkeypatch, observed_appends):
    from app.business.room_messages import RoomMessages, WorkspaceAddress
    from app.services import cloud_agent, push

    post_message = RoomMessages.post_message

    async def post_to_workspace(self, message, key=None):
        assert isinstance(message.target, WorkspaceAddress)
        return await post_message(self, message, key)

    snapshots = []
    monkeypatch.setattr(RoomMessages, "post_message", post_to_workspace)
    monkeypatch.setattr(push, "fanout_for_event", lambda _, snapshot: snapshots.append(snapshot))
    monkeypatch.setattr(cloud_agent._followup_executor, "submit", lambda *args: None)
    asyncio.run(cloud_agent._post_response(
        db, workspace["id"], "core", "agent-alpha", "Answer to a legacy trigger", depth=0,
        trigger_source="system:legacy", in_reply_to="trigger",
    ))

    snapshot, = snapshots
    assert observed_appends == [snapshot["id"]]
    stored = db.get(EventRecord, snapshot["id"])
    assert (stored.target, stored.visibility) == ("system:legacy", "direct")
    assert stored.metadata_["in_reply_to"] == "trigger"
    assert "target_agents" not in stored.metadata_


@pytest.mark.parametrize("source", ["human:sender@example.test", "openagents:agent-alpha"])
def test_dm_notification_is_written_once_by_the_correct_delivery_path(client, workspace, db, monkeypatch, source):
    from app.database import SessionLocal
    from app.services import notify, people_notify, push

    recipient = "test@example.com"
    query = select(NotificationRecord).where(
        NotificationRecord.workspace_id == workspace["id"], NotificationRecord.kind == "dm",
        NotificationRecord.recipient_email == recipient, NotificationRecord.created_by == source,
    )
    notify_people = people_notify.notify_people_for_event
    fanout = push.fanout_for_event
    steps = []
    pushed = []

    def record_notify(*args):
        steps.append("notify")
        return notify_people(*args)

    def record_fanout(wid, snapshot):
        with SessionLocal() as session:
            count = len(session.scalars(query).all())
        steps.append(("fanout", count))
        fanout(wid, snapshot)

    monkeypatch.setattr(people_notify, "notify_people_for_event", record_notify)
    monkeypatch.setattr(push, "fanout_for_event", record_fanout)
    monkeypatch.setattr(notify, "_dispatch", lambda snapshot: pushed.append(snapshot["id"]))
    body = message(workspace, source=source, target=f"human:{recipient}", visibility="direct")
    headers = {"X-Workspace-Token": workspace["token"]}

    response = client.post("/v1/events", json=body, headers=headers)
    retry = client.post("/v1/events", json=body, headers=headers)
    assert response.status_code == retry.status_code == 200
    assert response.json() == retry.json()
    assert steps == (["notify", ("fanout", 1)] if source.startswith("human:")
                     else [("fanout", 0), "notify"])
    assert pushed == [db.scalars(query).one().id]


@pytest.mark.parametrize("status, operation", [(None, "send_message"), ("completed", "answer")])
def test_connector_dm_uses_driving_port_and_only_answers_a_completion(
    client, workspace, monkeypatch, status, operation,
):
    from app.boundary import conversations
    from app.business.conversations import AppendedMessage

    calls = []

    class DirectPostPort:
        async def send_message(self, message, key):
            calls.append(("send_message", None, message, key))
            return AppendedMessage(replace(message, id="from-port", timestamp=999), ())

        async def answer(self, item, reply, key):
            calls.append(("answer", item, reply, key))
            return AppendedMessage(replace(reply, id="from-port", timestamp=999), ())

    _, http_scope, hosted_scope = conversations._direct_posts
    monkeypatch.setattr(conversations, "_direct_posts", (DirectPostPort(), http_scope, hosted_scope))
    parent = str(uuid.uuid4())
    metadata = {"in_reply_to": parent}
    if status:
        metadata["status_kind"] = status
    body = message(workspace, target="human:recipient@example.test", visibility="direct", metadata=metadata)
    headers = {"X-Workspace-Token": workspace["token"]}

    response = client.post("/v1/events", json=body, headers=headers)
    assert response.status_code == 200, response.text
    actual = response.json()["data"]
    assert actual == {"id": "from-port", "type": body["type"], "source": body["source"],
                      "target": body["target"], "payload": body["payload"], "metadata": metadata,
                      "timestamp": 999}
    (called, item, request, key), = calls
    assert called == operation and item == (parent if status else None)
    assert request.network_id == workspace["id"] and request.visibility == "direct"
    assert request.payload == body["payload"] and request.metadata == metadata
    assert key == body["idempotency_key"]


@pytest.mark.parametrize(("status", "operation"), [(None, "post_message"), ("completed", "answer")])
def test_connector_room_post_translates_the_driving_port_call_and_receipt(client, workspace, monkeypatch, status, operation):
    from app.boundary import conversations
    from app.business.room_messages import RoomMessageReceipt

    calls = []

    class RoomPostPort:
        async def post_message(self, message, key):
            calls.append(("post_message", None, message, key))
            return RoomMessageReceipt(replace(message, id="from-port", timestamp=999))

        async def answer(self, item, reply, key):
            calls.append(("answer", item, reply, key))
            return RoomMessageReceipt(replace(reply, id="from-port", timestamp=999))

    _, scope = conversations._room_posts
    monkeypatch.setattr(conversations, "_room_posts", (RoomPostPort(), scope))
    parent = str(uuid.uuid4())
    metadata = {"in_reply_to": parent}
    if status:
        metadata["status_kind"] = status
    body = message(workspace, metadata=metadata)
    response = client.post("/v1/events", json=body, headers={"X-Workspace-Token": workspace["token"]})

    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"id": "from-port", "type": body["type"], "source": body["source"],
                                      "target": body["target"], "payload": body["payload"], "metadata": metadata,
                                      "timestamp": 999}
    (called, item, request, key), = calls
    assert called == operation and item == (parent if status else None)
    assert request.network_id == workspace["id"] and request.visibility == "channel"
    assert request.payload == body["payload"] and request.metadata == metadata
    assert key == body["idempotency_key"]


def test_dm_poll_uses_the_read_driving_port_and_returns_its_page(client, workspace, monkeypatch):
    from app.boundary import conversations
    from app.business.conversations import Message, Page, Poll

    pair = "human:sender@example.test,openagents:agent-alpha"
    expected = Message("from-read-port", workspace["id"], "workspace.message.posted",
                       "human:sender@example.test", "openagents:agent-alpha", 123,
                       {"content": "from reader"}, {}, "direct")
    calls = []

    class ReadPort:
        def read_dm(self, request):
            calls.append(request)
            return Page([expected])

    _, open_scope = conversations._binding
    monkeypatch.setattr(conversations, "_binding", (ReadPort(), open_scope))
    response = client.get("/v1/events", params={"network": workspace["id"], "conversation": pair, "limit": 7},
                          headers={"X-Workspace-Token": workspace["token"]})
    assert response.status_code == 200, response.text
    (request,) = calls
    assert isinstance(request, Poll) and request.conversation == pair and request.limit == 7
    assert response.json()["data"] == {
        "events": [{"id": expected.id, "type": expected.type, "source": expected.source, "target": expected.target,
                    "payload": expected.payload, "metadata": {}, "timestamp": 123, "visibility": "direct"}],
        "has_more": False, "oldest_id": expected.id, "newest_id": expected.id,
    }


@pytest.mark.parametrize("commit", [True, False])
def test_gated_dm_and_its_card_share_the_operation_commit(
    client, workspace, db, monkeypatch, observed_appends, commit,
):
    from app.infrastructure.postgres.conversations import PostgresUnitOfWork
    from app.models import ApprovalRequest
    from app.pipeline_factory import pipeline

    recipient = "openagents:agent-alpha"
    member = db.get(WorkspaceMember, (workspace["id"], "agent-alpha"))
    member.request_approver_email = "test@example.com"
    db.commit()

    async def unexpected_pipeline(*args):
        pytest.fail("gated DM or its card reached the legacy pipeline")

    monkeypatch.setattr(pipeline, "process", unexpected_pipeline)
    if not commit:
        def fail(_work):
            raise RuntimeError("cannot commit the DM")

        monkeypatch.setattr(PostgresUnitOfWork, "commit", fail)
    body = message(workspace, source="human:sender@example.test", target=recipient, visibility="direct", metadata={})
    headers = {"X-Workspace-Token": workspace["token"]}
    with patch("app.services.push.fanout_for_event") as push, patch("app.services.notify._dispatch") as notify:
        if commit:
            response = client.post("/v1/events", json=body, headers=headers)
            assert response.status_code == 200, response.text
        else:
            with pytest.raises(RuntimeError, match="cannot commit the DM"):
                client.post("/v1/events", json=body, headers=headers)

    card, parent = observed_appends
    if commit:
        assert parent == response.json()["data"]["id"]
        assert db.get(EventRecord, parent).metadata_["target_agents"] == ["__no_response__"]
        assert db.get(EventRecord, card).payload["message_type"] == "approval"
        approval = db.scalars(select(ApprovalRequest)).one()
        assert approval.request_event_id == card
        assert approval.policy_requirements["trigger_event_id"] == parent
        push.assert_called_once()
        notify.assert_called_once()
    else:
        assert db.get(EventRecord, parent) is None and db.get(EventRecord, card) is None
        assert db.scalars(select(ApprovalRequest)).all() == []
        assert db.scalars(select(NotificationRecord)).all() == []
        push.assert_not_called()
        notify.assert_not_called()
