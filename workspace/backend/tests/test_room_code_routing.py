"""Characterize code examples and server-owned denial facts over the room wire."""

import pytest
from sqlalchemy import delete, select

from app.models import ChannelHumanMember, ChannelMember, EventRecord, WorkspaceMember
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


def test_group_between_rendered_code_spans_wakes_room_bots(client, workspace, thread, ann, db):
    thread.response_mode = "passive"
    db.commit()
    content = "The syntax is `` ` ``. @bots please explain `x`."
    message = post_room_message(client, workspace, thread, content, headers=ann)
    assert set(message["metadata"]["target_agents"]) == {"agent-alpha", "agent-beta"}


def test_double_backtick_code_alone_does_not_wake_the_named_bot(client, workspace, thread, ann, db):
    thread.response_mode = "passive"
    db.commit()
    message = post_room_message(client, workspace, thread, "Please explain ``@agent-beta``", headers=ann)
    assert message["metadata"]["target_agents"] == ["__no_response__"]


@pytest.mark.parametrize(("content", "targets"), [
    pytest.param('Please review [the docs][doc].\n\n[doc]: https://example.test "`@agent-beta`"',
                 ["__no_response__"], id="reference-title-code"),
    pytest.param('Please review [the docs][doc].\n\n[doc]: https://example.test "@agent-beta"',
                 ["agent-beta"], id="reference-title-bare"),
    pytest.param('Please review [the docs](https://example.test "`@agent-beta`").',
                 ["__no_response__"], id="inline-link-title"),
    pytest.param('Please review ![`@agent-beta`](https://example.test/help.png).',
                 ["__no_response__"], id="image-alt"),
    pytest.param('Please review [A][a] and [B][b].\n\n'
                 '[a]: https://example.test/a "`@agent-beta"\n\n'
                 '[b]: https://example.test/b "example`"',
                 ["__no_response__"], id="cross-reference-definitions"),
    pytest.param("Please review note`example`@agent-beta", ["__no_response__"], id="joined-prefix"),
    pytest.param("Please review @agent-beta`example`+ops", ["__no_response__"], id="joined-suffix"),
    pytest.param("Please review note``example``@agent-beta", ["__no_response__"], id="double-backtick-prefix"),
    pytest.param("Please review @agent-beta``example``+ops", ["__no_response__"], id="double-backtick-suffix"),
    pytest.param("Please review @agent-be`example`ta", ["agent-beta"], id="joined-handle"),
    pytest.param("Please see this.\n\n[^@agent-beta]: ~~~\n    example\n    ~~~",
                 ["agent-beta"], id="footnote-fence-label"),
])
def test_legacy_code_spans_keep_v81_recipients(client, workspace, thread, ann, db, content, targets):
    thread.response_mode = "passive"
    db.commit()
    message = post_room_message(client, workspace, thread, content, headers=ann)
    assert message["metadata"]["target_agents"] == targets


def test_tilde_fence_between_html_tags_masks_the_bot_handle(client, workspace, thread, ann, db):
    thread.response_mode = "passive"
    db.commit()
    message = post_room_message(client, workspace, thread, "<div>\n~~~\n@agent-beta\n~~~\n</div>", headers=ann)
    assert message["metadata"]["target_agents"] == ["__no_response__"]


@pytest.mark.parametrize("content", [
    pytest.param("| ``@agent-beta\\|example`` | @agent-alpha |\n| --- | --- |", id="table-cell"),
    pytest.param("> Explain ``this example\n> @agent-beta``\n\nPlease ask @agent-alpha", id="multiline-quote"),
])
def test_double_backtick_code_masks_only_its_span(client, workspace, thread, ann, db, content):
    thread.response_mode = "passive"
    db.commit()
    message = post_room_message(client, workspace, thread, content, headers=ann)
    assert message["metadata"]["target_agents"] == ["agent-alpha"]


@pytest.mark.parametrize(("footnote", "targets"), [
    pytest.param("`@bots`", ["agent-alpha"], id="group-in-code"),
    pytest.param("`example` then ask @agent-beta", ["agent-alpha", "agent-beta"], id="named-outside-code"),
    pytest.param("~~~text\n    @bots\n    ~~~", ["agent-alpha"], id="tilde-fence"),
    pytest.param("```text\n    @bots\n    ```", ["agent-alpha"], id="backtick-fence"),
    pytest.param("\n\n        @bots", ["agent-alpha"], id="indented-block"),
])
def test_passive_footnote_keeps_prose_and_masks_code(client, workspace, thread, ann, db, footnote, targets):
    thread.response_mode = "passive"
    db.commit()
    message = post_room_message(client, workspace, thread, f"@agent-alpha explain [^1]\n\n[^1]: {footnote}",
                                headers=ann)
    assert message["metadata"]["target_agents"] == targets


def keep_only_alpha(db, room):
    db.execute(delete(ChannelMember).where(ChannelMember.channel_id == room.id, ChannelMember.agent_name == "agent-beta"))
    db.execute(delete(ChannelHumanMember).where(
        ChannelHumanMember.channel_id == room.id, ChannelHumanMember.user_email == "ben@issue.test",
    ))


def add_denied_agent(db, workspace, thread, name="agent-private"):
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name=name,
                           owner_email="ben@issue.test", status="online"))
    db.add(ChannelMember(channel_id=thread.id, agent_name=name))


def denial_notices(db, target):
    return db.scalars(select(EventRecord).where(
        EventRecord.target == target, EventRecord.source == "system:workspace",
        EventRecord.metadata_["system_notice"].as_string() == "agent_access_required",
    )).all()


@pytest.mark.parametrize("mode", ["passive", "proactive"])
@pytest.mark.parametrize("one_bot", [True, False], ids=["one-bot", "several-bots"])
@pytest.mark.parametrize("group", ["@all", "@bots"])
def test_group_in_code_alone_follows_room_mode(client, workspace, thread, ann, db, mode, one_bot, group):
    thread.response_mode = mode
    if one_bot:
        keep_only_alpha(db, thread)
    db.commit()
    message = post_room_message(client, workspace, thread, f"Please explain `{group}`", headers=ann)
    meta = message["metadata"]
    if group == "@all":
        assert meta["target_agents"] == ["__no_response__"]
        assert "routing_choice" not in meta
        return
    control = post_room_message(client, workspace, thread, "Please explain the example", headers=ann)
    control_meta = control["metadata"]
    expected = ["agent-alpha"] if mode == "proactive" and one_bot else ["__no_response__"]
    assert meta["target_agents"] == control_meta["target_agents"] == expected
    assert meta.get("routing_choice") == control_meta.get("routing_choice")
    if mode == "proactive" and not one_bot:
        assert meta["routing_choice"]["status"] == "pending"
        assert set(meta["routing_choice"]["candidates"]) == {"agent-alpha", "agent-beta"}
    else:
        assert "routing_choice" not in meta


@pytest.mark.parametrize(("room_name", "address"), [
    pytest.param("routines:code-example", "@all", id="routine-queue"),
    pytest.param("task:code-example", "@all", id="task-room"),
    pytest.param("routing-test", "@everyone", id="everyone"),
    pytest.param("routing-test", "@ann@issue.test", id="person"),
])
def test_people_only_check_keeps_raw_text(client, workspace, thread, ann, db, room_name, address):
    thread.name = room_name
    thread.response_mode = "proactive"
    keep_only_alpha(db, thread)
    db.commit()
    message = post_room_message(client, workspace, thread, f"Please explain `{address}`", headers=ann)
    assert message["metadata"]["target_agents"] == ["__no_response__"]
    assert "routing_choice" not in message["metadata"]


@pytest.mark.parametrize("group", ["@all", "@bots"])
def test_code_only_denied_agent_keeps_notice(client, workspace, thread, ann, db, group):
    thread.response_mode = "proactive"
    keep_only_alpha(db, thread)
    add_denied_agent(db, workspace, thread)
    db.commit()
    message = post_room_message(client, workspace, thread, f"Please explain `{group} @agent-private`", headers=ann)
    meta = message["metadata"]
    assert meta["blocked_agents"] == ["agent-private"]
    assert meta["target_agents"] == ["__no_response__"]
    if group == "@all":
        assert "routing_choice" not in meta
    else:
        control = post_room_message(client, workspace, thread, "Please explain the example", headers=ann)
        assert meta["routing_choice"] == control["metadata"]["routing_choice"]
        assert meta["routing_choice"]["candidates"] == ["agent-alpha"]
    (notice,) = denial_notices(db, message["target"])
    assert "agent-private" in notice.payload["content"]
    assert notice.metadata_["target_agents"] == ["__no_response__"]


@pytest.mark.parametrize(("content", "allow_alpha"), [
    pytest.param("Please explain `@bots @agent-private`", False, id="only-denied-member"),
    pytest.param("Please ask @agent-private+ops", True, id="denied-with-suffix"),
    pytest.param("Please ask @agent-private`example`ops", True, id="denied-before-code"),
    pytest.param(r"Please ask \`@agent-private\`.", True, id="denied-between-escaped-backticks"),
])
def test_room_preserves_denial_and_saves_one_notice(client, workspace, thread, ann, db, content, allow_alpha):
    thread.response_mode = "proactive"
    keep_only_alpha(db, thread)
    if not allow_alpha:
        db.execute(delete(ChannelMember).where(ChannelMember.channel_id == thread.id))
    add_denied_agent(db, workspace, thread)
    db.commit()

    message = post_room_message(client, workspace, thread, content, headers=ann)
    meta = message["metadata"]
    assert meta["blocked_agents"] == ["agent-private"]
    assert meta["target_agents"] == ["__no_response__"]
    assert "routing_choice" not in meta
    (notice,) = denial_notices(db, message["target"])
    assert "agent-private" in notice.payload["content"]


def test_room_preserves_distinct_denial_notices(client, workspace, thread, ann, db):
    thread.response_mode = "proactive"
    add_denied_agent(db, workspace, thread)
    add_denied_agent(db, workspace, thread, "agent-other-private")
    db.commit()
    message = post_room_message(client, workspace, thread,
                                "Please ask @agent-private and @agent-other-private", headers=ann)
    assert message["metadata"]["target_agents"] == ["__no_response__"]
    notices = denial_notices(db, message["target"])
    assert len(notices) == 2
    assert len({notice.payload["content"] for notice in notices}) == 2


@pytest.mark.parametrize(("content", "blocked", "notified"), [
    pytest.param("Please explain", [], ["agent-private", "agent-other-private"], id="no-handle"),
    pytest.param("Please explain `@bots @agent-private`", ["agent-private"],
                 ["agent-private"], id="code-only-denial"),
])
def test_unaddressed_message_with_no_eligible_room_bot(client, workspace, thread, ann, db, content, blocked, notified):
    thread.response_mode = "proactive"
    db.execute(delete(ChannelMember).where(ChannelMember.channel_id == thread.id))
    add_denied_agent(db, workspace, thread)
    add_denied_agent(db, workspace, thread, "agent-other-private")
    db.commit()
    message = post_room_message(client, workspace, thread, content, headers=ann)
    assert message["metadata"]["blocked_agents"] == blocked
    assert message["metadata"]["target_agents"] == ["__no_response__"]
    notices = denial_notices(db, message["target"])
    assert len(notices) == len(notified)
    for name in notified:
        assert sum(name in notice.payload["content"] for notice in notices) == 1


@pytest.mark.parametrize(("source", "kind", "content", "denial", "targets"), [
    ("human:alice", "chat", "@agent-alpha please review", ["agent-alpha"], ["agent-alpha"]),
    ("human:alice", "chat", "@agent-alpha please review", True, ["agent-alpha"]),
    ("human:alice", "chat", "Please ask @agent-alpha", True, ["agent-alpha"]),
    ("openagents:agent-alpha", "chat", "Later I mentioned @agent-beta", ["agent-beta"], ["__no_response__"]),
    ("human:alice", "status", "Request status", ["agent-alpha"], ["__no_response__"]),
], ids=["person-list", "person-boolean", "non-leading-person-boolean", "bot-chat", "non-chat"])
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
