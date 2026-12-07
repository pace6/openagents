"""Recipients at the room, Sharing and Hub post entry points."""

import pytest
from sqlalchemy import select

from app.models import EventRecord, WorkspaceMember
from tests.test_agent_hub import api_key, auth, no_cloud_dispatch, person, session_secret  # noqa: F401
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.test_room_mention_characterization import ann, thread  # noqa: F401
from tests.test_sharing import _join, _request, no_push  # noqa: F401


@pytest.mark.parametrize("content", [
    pytest.param("Review this with @agent-beta", id="mention-after-text"),
    pytest.param("@agent-beta review this", id="mention-before-text"),
])
def test_sharing_starter_recipients(client, workspace, sign_in, db, content):
    mia = sign_in(workspace, "mia")
    _join(client, workspace, "agent-beta")
    for name in ("agent-alpha", "agent-beta"):
        db.get(WorkspaceMember, (workspace["id"], name)).owner_email = "mia@issue.test"
    db.commit()
    response = _request(client, workspace, "agent-alpha", mia, content)
    assert response.status_code == 200, response.text
    message = db.get(EventRecord, response.json()["data"]["message_id"])
    assert message.payload["content"] == f"@agent-alpha {content}"
    assert message.metadata_["target_agents"] == ["agent-alpha", "agent-beta"]


def test_room_http_client_target_agents_do_not_override_routing(client, workspace, thread, ann):
    response = client.post("/v1/events", headers=ann, json={
        "network": workspace["id"],
        "type": "workspace.message.posted",
        "source": "human:ann@issue.test",
        "target": f"channel/{thread.name}",
        "payload": {"content": "Please check with @agent-alpha", "message_type": "chat"},
        "metadata": {"target_agents": ["agent-beta"]},
    })
    assert response.status_code == 200, response.text
    assert response.json()["data"]["metadata"]["target_agents"] == ["agent-alpha"]


def test_room_http_client_cannot_select_the_issue_mention_rule(client, workspace, thread, ann):
    response = client.post("/v1/events", headers=ann, json={
        "network": workspace["id"],
        "type": "workspace.message.posted",
        "source": "human:ann@issue.test",
        "target": f"channel/{thread.name}",
        "payload": {"content": "@agent-alpha review with @agent-beta", "message_type": "chat"},
        "metadata": {"mention_rule": "leading_first"},
    })
    assert response.status_code == 200, response.text
    assert response.json()["data"]["metadata"]["target_agents"] == ["agent-alpha", "agent-beta"]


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
