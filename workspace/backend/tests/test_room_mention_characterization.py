"""Room mention routing outcomes at the message posting entry points."""

import pytest

from app.config import config
from app.models import Channel, ChannelHumanMember, ChannelMember, WorkspaceMember
from app.services.guest_identity import GUEST_CAPABILITY
from tests.characterization_helpers import join_share_guest, published_share, saved, share_token, sign_in  # noqa: F401
from tests.test_visibility import no_push  # noqa: F401


@pytest.fixture
def ann(workspace, sign_in):
    return sign_in(workspace, "ann")


@pytest.fixture
def thread(db, workspace, ann, sign_in, monkeypatch):
    sign_in(workspace, "ben")
    monkeypatch.setattr(config, "ROUTER_LLM_ENABLED", False)
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).owner_email = "ann@issue.test"
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta",
                           owner_email="ann@issue.test", status="online"))
    room = Channel(workspace_id=workspace["id"], name="routing-test", title="Routing test",
                   status="active", visibility="private")
    db.add(room)
    db.flush()
    db.add_all(ChannelMember(channel_id=room.id, agent_name=name) for name in ("agent-alpha", "agent-beta"))
    db.add_all(ChannelHumanMember(channel_id=room.id, user_email=email)
               for email in ("ann@issue.test", "ben@issue.test"))
    db.commit()
    return room


def post_room_message(client, workspace, room, content, *, headers, source="human:ann@issue.test"):
    return saved(client.post("/v1/events", headers=headers, json={
        "network": workspace["id"],
        "type": "workspace.message.posted",
        "source": source,
        "target": f"channel/{room.name}",
        "payload": {"content": content, "message_type": "chat"},
    }))


@pytest.mark.parametrize(("content", "targets"), [
    pytest.param("@agent-alpha please review", ["agent-alpha"], id="leading-bot"),
    pytest.param("@agent-beta @agent-alpha please review", ["agent-beta", "agent-alpha"], id="consecutive-leading"),
    pytest.param("@agent-alpha and@agent-beta please review", ["agent-alpha"], id="leading-and-without-space"),
    pytest.param("@agent-alpha please review with @agent-beta", ["agent-alpha", "agent-beta"], id="leading-and-later"),
    pytest.param("Please review with @agent-beta", ["agent-beta"], id="later-only"),
    pytest.param("@agent-alpha ask @all to review", ["agent-alpha", "agent-beta"], id="leading-and-all"),
    pytest.param("@agent-alpha ask @bots to review", ["agent-alpha", "agent-beta"], id="leading-and-bots"),
])
def test_room_post_routes_human_mentions(client, workspace, thread, ann, content, targets):
    message = post_room_message(client, workspace, thread, content, headers=ann)
    assert message["metadata"]["target_agents"] == targets


@pytest.mark.parametrize(("content", "targets"), [
    pytest.param("@agent-alpha review with @agent-private", ["agent-alpha"], id="leading-allowed"),
    pytest.param("Hi @agent-alpha @agent-private", ["agent-alpha"], id="later-allowed"),
])
def test_room_post_routes_allowed_mentions_with_a_denied_bot(client, workspace, thread, ann, db, content, targets):
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-private",
                           owner_email="ben@issue.test", status="online"))
    db.add(ChannelMember(channel_id=thread.id, agent_name="agent-private"))
    db.commit()

    message = post_room_message(client, workspace, thread, content, headers=ann)
    assert message["metadata"]["blocked_agents"] == ["agent-private"]
    assert message["metadata"]["target_agents"] == targets


def test_passive_room_still_routes_a_persons_later_mention(client, workspace, thread, ann, db):
    thread.response_mode = "passive"
    db.commit()
    message = post_room_message(client, workspace, thread, "Please review with @agent-beta", headers=ann)
    assert message["metadata"]["target_agents"] == ["agent-beta"]


def test_passive_room_bot_does_not_wake_a_bot_mentioned_after_text(client, workspace, thread, db):
    thread.response_mode = "passive"
    db.commit()
    message = post_room_message(
        client, workspace, thread, "I heard from @agent-beta",
        source="openagents:agent-alpha", headers={"X-Workspace-Token": workspace["token"]},
    )
    assert message["metadata"]["target_agents"] == ["__no_response__"]


def test_guest_later_mention_wakes_the_named_bot_without_group_expansion(client, db):
    share = published_share(client)
    room = db.query(Channel).filter_by(workspace_id=share["workspaceId"], name=share["channel"]["name"]).one()
    db.add(WorkspaceMember(workspace_id=share["workspaceId"], agent_name="proofreader",
                           status="online", capabilities=[GUEST_CAPABILITY]))
    db.add(ChannelMember(channel_id=room.id, agent_name="proofreader"))
    db.commit()
    token = share_token(share)
    guest = join_share_guest(client, token)
    message = saved(client.post(
        f"/v1/guest-links/public/{token}/messages",
        json={"content": "Please ask @pr-reviewer to review with @bots"},
        headers={"X-Guest-Session": guest["session"]},
    ))

    for name, addressed in (("pr-reviewer", True), ("proofreader", False)):
        polled = saved(client.get("/v1/events", params={
            "network": share["workspaceId"], "channel": room.name,
            "type": "workspace.message.posted", "target_agents": name,
        }, headers={"X-Workspace-Token": share["token"], "X-Agent-Name": name}))
        assert any(event["id"] == message["id"] for event in polled["events"]) is addressed
