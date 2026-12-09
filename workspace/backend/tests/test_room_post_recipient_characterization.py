"""Sharing and Hub send their selected recipients to the Room operation."""

from contextlib import nullcontext
from dataclasses import replace

import pytest

from app.boundary import conversations, room_lifecycle, sharing
from app.business.conversations import AppendedMessage
from app.business.room_messages import RoomMessageReceipt
from app.business.room_routing import HumanMentionRule
from app.models import WorkspaceMember
from tests.test_agent_hub import api_key, auth, no_cloud_dispatch, person, session_secret  # noqa: F401
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.test_sharing import _join, _request, no_push  # noqa: F401
from tests.unit.test_room_post_rules import posting_rules
from tests.unit.test_room_recipient_selection import RoutingSetup


class MemoryRoomPosts:
    def __init__(self, room_name):
        routing = RoutingSetup()
        routing.facts.members = tuple(routing.agents.values())
        routing.facts.channel = replace(routing.facts.channel, name=room_name, agents=("agent-alpha",))
        self.rules = posting_rules(routing.facts, routing.selection)
        self.saved = []

    async def post_message(self, message, key):
        plan = await self.rules.prepare(message)
        self.saved.append(plan.message)
        return RoomMessageReceipt(plan.message)

    async def stage_message(self, message, prepared=None, *, mention_rule=HumanMentionRule.ANYWHERE,
                            stage_parent=None):
        plan = await self.rules.prepare(message, mention_rule=mention_rule)
        self.saved.append(plan.message)
        return AppendedMessage(plan.message, ())


class ExistingRoom:
    def __init__(self, name, rooms, check_room_create):
        self.name = name
        self.rooms = rooms
        self.check_room_create = check_room_create

    def create_room(self, change):
        return replace(change, metadata={**change.metadata, "channel_name": self.name})

    def stage_create_room(self, change):
        name = change.payload["name"]
        self.rooms.rooms[name] = replace(self.rooms.rooms[self.name], name=name)
        return change


@pytest.fixture
def room_posts(monkeypatch, workspace):
    def scope(*args, **kwargs):
        return nullcontext()

    posts = MemoryRoomPosts(workspace["channel"]["name"])
    monkeypatch.setattr(conversations, "_room_posts", (posts, scope))
    monkeypatch.setattr(conversations, "_staging", (posts, None, scope, None))
    rooms = ExistingRoom(workspace["channel"]["name"], posts.rules.rooms, room_lifecycle._rooms.check_room_create)
    monkeypatch.setattr(room_lifecycle, "_rooms", rooms)
    starter_rooms = sharing._starter.request_rooms
    monkeypatch.setattr(starter_rooms, "posts", posts)
    monkeypatch.setattr(starter_rooms, "rooms", rooms)
    monkeypatch.setattr(starter_rooms, "post_scope", scope)
    return posts


@pytest.mark.parametrize("content", [
    pytest.param("Review this with @agent-beta", id="mention-after-text"),
    pytest.param("@agent-beta review this", id="mention-before-text"),
])
def test_sharing_starter_recipients(client, workspace, sign_in, db, room_posts, content):
    mia = sign_in(workspace, "mia")
    _join(client, workspace, "agent-beta")
    for name in ("agent-alpha", "agent-beta"):
        db.get(WorkspaceMember, (workspace["id"], name)).owner_email = "mia@issue.test"
    db.commit()
    response = _request(client, workspace, "agent-alpha", mia, content)
    assert response.status_code == 200, response.text
    message, = room_posts.saved
    assert response.json()["data"]["message_id"] == message.id
    assert message.payload["content"] == f"@agent-alpha {content}"
    assert message.metadata["target_agents"] == ["agent-alpha", "agent-beta"]


@pytest.mark.parametrize("content", [
    pytest.param("Review this with @agent-beta", id="mention-after-text"),
    pytest.param("@agent-beta review this", id="mention-before-text"),
])
def test_hub_delegate_and_reply_with_a_selected_bot(client, workspace, api_key, person, db, room_posts, content):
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
    response = client.post(f"/v1/hub/threads/{room}/messages", headers=headers, json={
        "content": content, "agents": ["agent-alpha"],
    })
    assert response.status_code == 200, response.text
    kickoff, reply = room_posts.saved
    assert kickoff.metadata["target_agents"] == ["agent-alpha", "agent-beta"]
    assert reply.metadata["target_agents"] == ["agent-alpha", "agent-beta"]
