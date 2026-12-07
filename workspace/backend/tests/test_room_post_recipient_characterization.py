"""Recipients at the room, Sharing and Hub post entry points."""

import pytest
from sqlalchemy import select

from app.models import EventRecord, WorkspaceMember
from tests.test_agent_hub import api_key, auth, no_cloud_dispatch, person, session_secret  # noqa: F401
from tests.test_issues import _bearer as _ann_bearer, two_members  # noqa: F401
from tests.test_routing_choice import thread  # noqa: F401
from tests.test_sharing import _bearer, _join, _make_personal, _request, no_push, people  # noqa: F401


@pytest.mark.parametrize("content", [
    pytest.param("Review this with @agent-beta", id="mention-after-text"),
    pytest.param("@agent-beta review this", id="mention-before-text"),
])
def test_sharing_starter_recipients(client, workspace, people, db, content):
    _join(client, workspace, "agent-beta")
    _make_personal(client, workspace, "agent-alpha", "mia")
    _make_personal(client, workspace, "agent-beta", "mia")
    response = _request(client, workspace, "agent-alpha", _bearer("mia", workspace), content)
    assert response.status_code == 200, response.text
    message = db.get(EventRecord, response.json()["data"]["message_id"])
    assert message.payload["content"] == f"@agent-alpha {content}"
    assert message.metadata_["target_agents"] == ["agent-alpha", "agent-beta"]


def test_room_http_client_target_agents_do_not_override_routing(client, workspace, thread):
    response = client.post("/v1/events", headers=_ann_bearer("ann"), json={
        "network": workspace["id"],
        "type": "workspace.message.posted",
        "source": "human:ann@acme.test",
        "target": f"channel/{thread.name}",
        "payload": {"content": "Please check with @agent-alpha", "message_type": "chat"},
        "metadata": {"target_agents": ["agent-beta"]},
    })
    assert response.status_code == 200, response.text
    assert response.json()["data"]["metadata"]["target_agents"] == ["agent-alpha"]


@pytest.mark.parametrize("content", [
    pytest.param("Review this with @agent-beta", id="mention-after-text"),
    pytest.param("@agent-beta review this", id="mention-before-text"),
])
def test_hub_delegate_and_reply_with_a_selected_bot(client, workspace, api_key, person, db, content):
    owner = person["user"].email
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).owner_email = owner
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta", owner_email=owner, status="online"))
    db.commit()
    headers = auth(api_key["key"])
    response = client.post("/v1/hub/threads", headers=headers, json={
        "task": content, "agents": ["agent-alpha"],
    })
    assert response.status_code == 200, response.text
    room = response.json()["data"]["thread"]
    messages = select(EventRecord).where(
        EventRecord.target == f"channel/{room}", EventRecord.type == "workspace.message.posted",
    )
    kickoff = db.scalars(messages).one()

    response = client.post(f"/v1/hub/threads/{room}/messages", headers=headers, json={
        "content": content, "agents": ["agent-alpha"],
    })
    assert response.status_code == 200, response.text
    reply = db.scalars(messages.where(EventRecord.id != kickoff.id)).one()
    assert kickoff.metadata_["target_agents"] == ["agent-alpha", "agent-beta"]
    assert reply.metadata_["target_agents"] == ["agent-alpha", "agent-beta"]
