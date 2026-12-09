"""Final-answer retry receipts must not route or notify twice."""
import asyncio
from dataclasses import replace
import uuid
import pytest
from unittest.mock import patch
from sqlalchemy import select
from app.models import EventRecord, WorkspaceMember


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


def test_capability_and_invalid_key(client, workspace):
    assert client.get('/v1/events/delivery-capabilities').json()['data']['idempotent_messages'] is True
    body = message(workspace, idempotency_key='not-a-uuid')
    assert client.post('/v1/events', json=body, headers={'X-Workspace-Token': workspace['token']}).status_code == 422


def test_unkeyed_stale_agent_post_leaves_no_message_or_delivery(client, workspace, db):
    member = db.get(WorkspaceMember, (workspace["id"], "agent-alpha"))
    member.session_id = "current"
    db.commit()
    body = message(workspace, metadata={"session_id": "replaced"})
    del body["idempotency_key"]

    with patch("app.cache.publish_event") as publish, patch("app.read_composition.PostAudienceRunner.tell") as tell:
        response = client.post("/v1/events", json=body, headers={"X-Workspace-Token": workspace["token"]})
    assert response.status_code == 401
    assert response.json()["message"].startswith("session_revoked:")
    assert db.scalars(select(EventRecord).where(EventRecord.source == body["source"],
                                                EventRecord.type == body["type"])).all() == []
    publish.assert_not_called()
    tell.assert_not_called()


def test_cloud_response_appends_once(workspace, db, monkeypatch, observed_appends):
    from app.read_composition import PostAudienceRunner
    from app.services import cloud_agent

    told = []
    monkeypatch.setattr(PostAudienceRunner, "tell", lambda self, message, **_: told.append(message))
    monkeypatch.setattr(cloud_agent._followup_executor, "submit", lambda *args: None)
    asyncio.run(cloud_agent._post_response(
        db, workspace["id"], f"channel/{workspace['channel']['name']}",
        "agent-alpha", "Answer from the cloud", depth=0, explicit_targets=[],
    ))
    message, = told
    assert observed_appends == [message.id]
    assert db.get(EventRecord, message.id).payload["content"] == "Answer from the cloud"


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
            return Page([expected], oldest_id=expected.id, newest_id=expected.id)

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
