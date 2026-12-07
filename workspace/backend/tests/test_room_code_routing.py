"""Characterize code examples and server-owned denial facts over the room wire."""

import pytest
from sqlalchemy import delete

from app.models import ChannelHumanMember, ChannelMember, EventRecord
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.test_room_mention_characterization import ann, no_push, post_room_message, thread  # noqa: F401


@pytest.mark.parametrize("example", [
    pytest.param("``@bots``", id="double-backticks"),
    pytest.param("@bo`x`ts", id="separated-fragments"),
    pytest.param("```@bots```", id="inline-triple-backticks"),
    pytest.param("\n~~~text\n@bots\n~~~", id="tilde-fence"),
])
def test_code_example_does_not_expand_a_named_recipient(client, workspace, thread, ann, db, example):
    thread.response_mode = "passive"
    db.commit()
    message = post_room_message(client, workspace, thread, f"@agent-alpha explain {example}", headers=ann)
    assert message["metadata"]["target_agents"] == ["agent-alpha"]


@pytest.mark.parametrize("mode", ["passive", "proactive"])
@pytest.mark.parametrize("one_bot", [True, False], ids=["one-bot", "several-bots"])
@pytest.mark.parametrize("group", ["@all", "@bots"])
def test_group_in_code_alone_follows_room_mode(client, workspace, thread, ann, db, mode, one_bot, group):
    thread.response_mode = mode
    if one_bot:
        db.execute(delete(ChannelMember).where(ChannelMember.channel_id == thread.id,
                                               ChannelMember.agent_name == "agent-beta"))
        db.execute(delete(ChannelHumanMember).where(ChannelHumanMember.channel_id == thread.id,
                                                    ChannelHumanMember.user_email == "ben@issue.test"))
    db.commit()
    message = post_room_message(client, workspace, thread, f"Please explain `{group}`", headers=ann)
    control = post_room_message(client, workspace, thread, "Please explain the example", headers=ann)
    meta, control_meta = message["metadata"], control["metadata"]
    expected = ["agent-alpha"] if mode == "proactive" and one_bot else ["__no_response__"]
    assert meta["target_agents"] == control_meta["target_agents"] == expected
    assert meta.get("routing_choice") == control_meta.get("routing_choice")
    if mode == "proactive" and not one_bot:
        assert meta["routing_choice"]["status"] == "pending"
        assert set(meta["routing_choice"]["candidates"]) == {"agent-alpha", "agent-beta"}
    else:
        assert "routing_choice" not in meta


@pytest.mark.parametrize(("source", "kind", "content", "denial", "targets"), [
    ("human:alice", "chat", "@agent-alpha please review", ["agent-alpha"], ["agent-alpha"]),
    ("human:alice", "chat", "@agent-alpha please review", True, ["agent-alpha"]),
    ("openagents:agent-alpha", "chat", "Later I mentioned @agent-beta", ["agent-beta"], ["__no_response__"]),
    ("human:alice", "status", "Request status", ["agent-alpha"], None),
], ids=["person-list", "person-boolean", "bot-chat", "non-chat"])
def test_unchecked_denial_metadata_remains_on_the_wire(client, workspace, thread, db, source, kind, content,
                                                       denial, targets):
    thread.visibility = "public"
    thread.response_mode = "passive"
    db.commit()
    message = saved(client.post("/v1/events", headers=machine(workspace), json={
        "network": workspace["id"], "type": "workspace.message.posted", "source": source,
        "target": f"channel/{thread.name}",
        "payload": {"content": content, "message_type": kind},
        "metadata": {"blocked_agents": denial},
    }))
    assert message["source"] == source
    assert "sender_email" not in message["payload"]
    assert message["metadata"]["blocked_agents"] == denial
    assert db.get(EventRecord, message["id"]).metadata_["blocked_agents"] == denial
    assert message["metadata"].get("target_agents") == targets
