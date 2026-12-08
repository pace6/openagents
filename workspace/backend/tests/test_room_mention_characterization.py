"""Room mention routing outcomes at the message posting entry points."""

import pytest
from sqlalchemy import select

from app.config import config
from app.models import Channel, ChannelHumanMember, ChannelMember, EventRecord, WorkspaceMember
from app.services.guest_identity import GUEST_CAPABILITY
from tests.characterization_helpers import join_share_guest, machine, published_share, saved, share_token, sign_in  # noqa: F401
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


def post_room_message(client, workspace, room, content, *, headers, source="human:ann@issue.test", metadata=None):
    return saved(client.post("/v1/events", headers=headers, json={
        "network": workspace["id"],
        "type": "workspace.message.posted",
        "source": source,
        "target": f"channel/{room.name}",
        "payload": {"content": content, "message_type": "chat"},
        "metadata": metadata or {},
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
    pytest.param("@agent-private please ask @bots", ["agent-alpha", "agent-beta"], id="denied-with-bots"),
    pytest.param("@agent-private please ask @all", ["agent-alpha", "agent-beta"], id="denied-with-all"),
    pytest.param("Please ask @agent-private", ["__no_response__"], id="denied-only"),
])
def test_room_post_routes_allowed_mentions_with_a_denied_bot(client, workspace, thread, ann, db, content, targets):
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-private",
                           owner_email="ben@issue.test", status="online"))
    db.add(ChannelMember(channel_id=thread.id, agent_name="agent-private"))
    db.commit()

    message = post_room_message(client, workspace, thread, content, headers=ann)
    assert message["metadata"]["blocked_agents"] == ["agent-private"]
    assert message["metadata"]["target_agents"] == targets
    notice = db.scalars(select(EventRecord).where(
        EventRecord.target == message["target"],
        EventRecord.source == "system:workspace",
        EventRecord.metadata_["system_notice"].as_string() == "agent_access_required",
    )).one()
    assert "agent-private" in notice.payload["content"]
    assert notice.metadata_["target_agents"] == ["__no_response__"]


@pytest.mark.parametrize("group", ["@all", "@bots"])
@pytest.mark.parametrize("example", [
    pytest.param("`{}`", id="inline"),
    pytest.param("\n```text\n{}\n```", id="fenced"),
])
@pytest.mark.parametrize(("prefix", "targets"), [
    pytest.param("@agent-alpha explain", ["agent-alpha"], id="leading-address"),
    pytest.param("Please explain", ["__no_response__"], id="code-only"),
])
def test_passive_room_ignores_group_examples_in_code(client, workspace, thread, ann, db, group, example, prefix, targets):
    thread.response_mode = "passive"
    db.commit()
    message = post_room_message(client, workspace, thread, f"{prefix} {example.format(group)}", headers=ann)
    assert message["metadata"]["target_agents"] == targets


@pytest.mark.parametrize("supplied", [["agent-alpha"], True], ids=["list", "boolean"])
def test_workspace_token_post_uses_only_server_denials(client, workspace, thread, db, supplied):
    thread.visibility = "public"
    db.commit()
    message = post_room_message(
        client, workspace, thread, "@agent-alpha please review", headers=machine(workspace),
        source="human:alice", metadata={"blocked_agents": supplied},
    )
    assert message["source"] == "human:alice"
    assert "sender_email" not in message["payload"]
    assert message["metadata"]["target_agents"] == ["agent-alpha"]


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


@pytest.mark.parametrize(("content", "reviewer_accepts_guests", "wakes_reviewer"), [
    pytest.param("Please ask @pr-reviewer to review with @bots", True, True, id="named-bot"),
    pytest.param("Please ask @bots to review", True, False, id="no-group-expansion"),
    pytest.param("Please ask @pr-reviewer to review", False, False, id="denied-named-bot"),
])
def test_guest_later_mention_wakes_only_an_allowed_named_bot(client, db, content, reviewer_accepts_guests, wakes_reviewer):
    share = published_share(client)
    room = db.query(Channel).filter_by(workspace_id=share["workspaceId"], name=share["channel"]["name"]).one()
    room.response_mode = "passive"
    if reviewer_accepts_guests:
        db.get(WorkspaceMember, (share["workspaceId"], "pr-reviewer")).capabilities = [GUEST_CAPABILITY]
    db.add(WorkspaceMember(workspace_id=share["workspaceId"], agent_name="proofreader",
                           status="online", capabilities=[GUEST_CAPABILITY]))
    db.add(ChannelMember(channel_id=room.id, agent_name="proofreader"))
    db.commit()
    token = share_token(share)
    guest = join_share_guest(client, token)
    message = saved(client.post(
        f"/v1/guest-links/public/{token}/messages",
        json={"content": content},
        headers={"X-Guest-Session": guest["session"]},
    ))

    stored = db.get(EventRecord, message["id"])
    if not reviewer_accepts_guests:
        assert "pr-reviewer" in stored.metadata_["blocked_agents"]
    assert stored.metadata_["target_agents"] == (["pr-reviewer"] if wakes_reviewer else ["__no_response__"])
    for name, addressed in (("pr-reviewer", wakes_reviewer), ("proofreader", False)):
        polled = saved(client.get("/v1/events", params={
            "network": share["workspaceId"], "channel": room.name,
            "type": "workspace.message.posted", "target_agents": name,
        }, headers={"X-Workspace-Token": share["token"], "X-Agent-Name": name}))
        assert any(event["id"] == message["id"] for event in polled["events"]) is addressed
