"""v81 room routing outcomes at the message posting entry points."""

import pytest

from app.models import Channel, ChannelMember, WorkspaceMember
from app.services.guest_identity import GUEST_CAPABILITY
from tests.characterization_helpers import join_share_guest, published_share, saved, share_token
from tests.test_issues import _bearer, two_members  # noqa: F401
from tests.test_routing_choice import thread  # noqa: F401
from tests.test_visibility import no_push  # noqa: F401


def post_room_message(client, workspace, room, content, *, source="human:ann@acme.test", headers=None):
    return saved(client.post("/v1/events", headers=headers if headers is not None else _bearer("ann"), json={
        "network": workspace["id"],
        "type": "workspace.message.posted",
        "source": source,
        "target": f"channel/{room.name}",
        "payload": {"content": content, "message_type": "chat"},
    }))


@pytest.mark.parametrize(("content", "targets"), [
    pytest.param("@agent-alpha please review", ["agent-alpha"], id="leading-bot"),
    pytest.param("@agent-beta @agent-alpha please review", ["agent-beta", "agent-alpha"], id="consecutive-leading"),
    pytest.param("@agent-alpha please review with @agent-beta", ["agent-alpha"], id="leading-and-later"),
    pytest.param("Please review with @agent-beta", ["agent-beta"], id="later-only"),
    pytest.param("@agent-alpha ask @all to review", ["agent-alpha"], id="leading-and-all"),
    pytest.param("@agent-alpha ask @bots to review", ["agent-alpha"], id="leading-and-bots"),
])
def test_room_post_routes_human_mentions(client, workspace, thread, content, targets):
    message = post_room_message(client, workspace, thread, content)
    assert message["metadata"]["target_agents"] == targets


def test_leading_allowed_bot_still_receives_post_with_a_blocked_bot(client, workspace, thread, db):
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-private",
                           owner_email="ben@acme.test", status="online"))
    db.add(ChannelMember(channel_id=thread.id, agent_name="agent-private"))
    db.commit()

    message = post_room_message(client, workspace, thread, "@agent-alpha review with @agent-private")
    assert message["metadata"]["blocked_agents"] == ["agent-private"]
    assert message["metadata"]["target_agents"] == ["agent-alpha"]


def test_passive_room_still_routes_a_persons_later_mention(client, workspace, thread, db):
    thread.response_mode = "passive"
    db.commit()
    message = post_room_message(client, workspace, thread, "Please review with @agent-beta")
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
