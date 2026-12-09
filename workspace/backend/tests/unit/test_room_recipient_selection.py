"""Room recipient selection over in-memory roster and Access facts."""

from asyncio import run
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from app.business.room_post_rules import RoomAgent
from app.business.room_routing import HumanMentionRule
from app.business.room_recipient_selection import RoomRecipientSelection, RoutingMember, RoutingPerson
from tests.unit.test_room_post_rules import MemoryRoomFacts, prepare


class MemoryRecipientFacts:
    def __init__(self, roster):
        self.roster = roster
        self.people_in_room = {"ann@issue.test", "ben@issue.test"}

    def members(self, names, *, active_only=False):
        return [
            RoutingMember(name, None, None, None, "online", None, None)
            for name in names if name in self.roster
        ]

    def room_people(self, room):
        return set(self.people_in_room)

    def people(self, emails):
        return [RoutingPerson(email, None) for email in emails]

    def agent_timeout(self):
        return timedelta(minutes=1)

    def latest_human_routing(self, room):
        return {}

    def routing_enabled(self):
        return False


class RoutingSetup:
    def __init__(self):
        self.facts = MemoryRoomFacts()
        self.facts.person = replace(self.facts.person, email="ann@issue.test")
        self.agents = {name: RoomAgent(name, None, None) for name in ("agent-alpha", "agent-beta")}
        self.participants = list(self.agents)
        self.reads = MemoryRecipientFacts(self.agents)
        self.selection = RoomRecipientSelection(self.reads, Mock())
        self.mode = "proactive"
        self.room_name = "routing-test"

    def only_alpha(self):
        self.participants.remove("agent-beta")
        self.reads.people_in_room.remove("ben@issue.test")

    def deny(self, name):
        self.agents[name] = RoomAgent(name, None, None)
        self.participants.append(name)
        self.facts.blocked.append(name)

    def post(self, content, *, source="human:ann@issue.test", **metadata):
        self.facts.members = tuple(self.agents.values())
        self.facts.channel = replace(
            self.facts.channel, name=self.room_name, response_mode=self.mode,
            agents=tuple(self.participants),
        )
        return prepare(self.facts, source=source, content=content, selection=self.selection,
                       sender_email=self.facts.person.email if source.startswith("human:") else None, **metadata)


@pytest.fixture
def routing():
    return RoutingSetup()


@pytest.mark.parametrize("example", [
    pytest.param("``@bots``", id="double-backticks"),
    pytest.param("@bo`x`ts", id="separated-fragments"),
    pytest.param("```@bots```", id="inline-triple-backticks"),
    pytest.param("\n~~~text\n@bots\n~~~", id="tilde-fence"),
])
def test_code_example_does_not_expand_a_named_recipient(routing, example):
    routing.mode = "passive"
    message = routing.post(f"@agent-alpha explain {example}")
    assert message.message.metadata["target_agents"] == ["agent-alpha"]


def test_group_between_rendered_code_spans_wakes_room_bots(routing):
    routing.mode = "passive"
    content = "The syntax is `` ` ``. @bots please explain `x`."
    message = routing.post(content)
    assert set(message.message.metadata["target_agents"]) == {"agent-alpha", "agent-beta"}


def test_double_backtick_code_alone_does_not_wake_the_named_bot(routing):
    routing.mode = "passive"
    message = routing.post("Please explain ``@agent-beta``")
    assert message.message.metadata["target_agents"] == ["__no_response__"]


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
def test_legacy_code_spans_keep_v81_recipients(routing, content, targets):
    routing.mode = "passive"
    message = routing.post(content)
    assert message.message.metadata["target_agents"] == targets


def test_tilde_fence_between_html_tags_masks_the_bot_handle(routing):
    routing.mode = "passive"
    message = routing.post("<div>\n~~~\n@agent-beta\n~~~\n</div>")
    assert message.message.metadata["target_agents"] == ["__no_response__"]


@pytest.mark.parametrize("content", [
    pytest.param("| ``@agent-beta\\|example`` | @agent-alpha |\n| --- | --- |", id="table-cell"),
    pytest.param("> Explain ``this example\n> @agent-beta``\n\nPlease ask @agent-alpha", id="multiline-quote"),
])
def test_double_backtick_code_masks_only_its_span(routing, content):
    routing.mode = "passive"
    message = routing.post(content)
    assert message.message.metadata["target_agents"] == ["agent-alpha"]


@pytest.mark.parametrize(("footnote", "targets"), [
    pytest.param("`@bots`", ["agent-alpha"], id="group-in-code"),
    pytest.param("`example` then ask @agent-beta", ["agent-alpha", "agent-beta"], id="named-outside-code"),
    pytest.param("~~~text\n    @bots\n    ~~~", ["agent-alpha"], id="tilde-fence"),
    pytest.param("```text\n    @bots\n    ```", ["agent-alpha"], id="backtick-fence"),
    pytest.param("\n\n        @bots", ["agent-alpha"], id="indented-block"),
])
def test_passive_footnote_keeps_prose_and_masks_code(routing, footnote, targets):
    routing.mode = "passive"
    message = routing.post(f"@agent-alpha explain [^1]\n\n[^1]: {footnote}")
    assert message.message.metadata["target_agents"] == targets


@pytest.mark.parametrize("mode", ["passive", "proactive"])
@pytest.mark.parametrize("one_bot", [True, False], ids=["one-bot", "several-bots"])
@pytest.mark.parametrize("group", ["@all", "@bots"])
def test_group_in_code_alone_follows_room_mode(routing, mode, one_bot, group):
    routing.mode = mode
    if one_bot:
        routing.only_alpha()
    message = routing.post(f"Please explain `{group}`")
    meta = message.message.metadata
    if group == "@all":
        assert meta["target_agents"] == ["__no_response__"]
        assert "routing_choice" not in meta
        return
    control = routing.post("Please explain the example")
    control_meta = control.message.metadata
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
def test_people_only_check_keeps_raw_text(routing, room_name, address):
    routing.room_name = room_name
    routing.mode = "proactive"
    routing.only_alpha()
    message = routing.post(f"Please explain `{address}`")
    assert message.message.metadata["target_agents"] == ["__no_response__"]
    assert "routing_choice" not in message.message.metadata


@pytest.mark.parametrize("group", ["@all", "@bots"])
def test_code_only_denied_agent_keeps_notice(routing, group):
    routing.mode = "proactive"
    routing.only_alpha()
    routing.deny("agent-private")
    message = routing.post(f"Please explain `{group} @agent-private`")
    meta = message.message.metadata
    assert meta["blocked_agents"] == ["agent-private"]
    assert meta["target_agents"] == ["__no_response__"]
    if group == "@all":
        assert "routing_choice" not in meta
    else:
        control = routing.post("Please explain the example")
        assert meta["routing_choice"] == control.message.metadata["routing_choice"]
        assert meta["routing_choice"]["candidates"] == ["agent-alpha"]
    (notice,) = message.changes.notices
    assert "agent-private" in notice.text


@pytest.mark.parametrize(("content", "allow_alpha"), [
    pytest.param("Please explain `@bots @agent-private`", False, id="only-denied-member"),
    pytest.param("Please ask @agent-private+ops", True, id="denied-with-suffix"),
    pytest.param("Please ask @agent-private`example`ops", True, id="denied-before-code"),
    pytest.param(r"Please ask \`@agent-private\`.", True, id="denied-between-escaped-backticks"),
])
def test_room_prepares_one_notice_for_the_denied_agent(routing, content, allow_alpha):
    routing.mode = "proactive"
    routing.only_alpha()
    if not allow_alpha:
        routing.participants = []
    routing.deny("agent-private")

    message = routing.post(content)
    meta = message.message.metadata
    assert meta["blocked_agents"] == ["agent-private"]
    assert meta["target_agents"] == ["__no_response__"]
    assert "routing_choice" not in meta
    (notice,) = message.changes.notices
    assert "agent-private" in notice.text


def test_room_preserves_distinct_denial_notices(routing):
    routing.mode = "proactive"
    routing.deny("agent-private")
    routing.deny("agent-other-private")
    message = routing.post("Please ask @agent-private and @agent-other-private")
    assert message.message.metadata["target_agents"] == ["__no_response__"]
    notices = message.changes.notices
    assert len(notices) == 2
    assert len({notice.text for notice in notices}) == 2


@pytest.mark.parametrize(("content", "blocked", "notified"), [
    pytest.param("Please explain", [], ["agent-private", "agent-other-private"], id="no-handle"),
    pytest.param("Please explain `@bots @agent-private`", ["agent-private"],
                 ["agent-private"], id="code-only-denial"),
])
def test_unaddressed_message_with_no_eligible_room_bot(routing, content, blocked, notified):
    routing.mode = "proactive"
    routing.participants = []
    routing.deny("agent-private")
    routing.deny("agent-other-private")
    message = routing.post(content)
    assert message.message.metadata["blocked_agents"] == blocked
    assert message.message.metadata["target_agents"] == ["__no_response__"]
    notices = message.changes.notices
    assert len(notices) == len(notified)
    for name in notified:
        assert sum(name in notice.text for notice in notices) == 1


@pytest.mark.parametrize(("source", "kind", "content", "denial", "targets"), [
    ("human:alice", "chat", "@agent-alpha please review", ["agent-alpha"], ["agent-alpha"]),
    ("human:alice", "chat", "@agent-alpha please review", True, ["agent-alpha"]),
    ("human:alice", "chat", "Please ask @agent-alpha", True, ["agent-alpha"]),
    ("openagents:agent-alpha", "chat", "Later I mentioned @agent-beta", ["agent-beta"], ["__no_response__"]),
    ("human:alice", "status", "Request status", ["agent-alpha"], ["__no_response__"]),
], ids=["person-list", "person-boolean", "non-leading-person-boolean", "bot-chat", "non-chat"])
def test_unchecked_denial_metadata_is_preserved(routing, source, kind, content,
                                                       denial, targets):
    routing.mode = "passive"
    routing.facts.person = replace(routing.facts.person, email=None, display_name="", scope_checks_mentions=False)

    post = routing.post(content, source=source, message_type=kind, blocked_agents=denial).message

    assert post.source == source
    assert "sender_email" not in post.payload
    assert post.metadata["blocked_agents"] == denial
    assert post.metadata.get("target_agents") == targets



@pytest.mark.parametrize(("content", "targets"), [
    pytest.param("@agent-alpha review with @agent-private", ["agent-alpha"], id="leading-allowed"),
    pytest.param("Hi @agent-alpha @agent-private", ["agent-alpha"], id="later-allowed"),
    pytest.param("@agent-private please ask @bots", ["agent-alpha", "agent-beta"], id="denied-with-bots"),
    pytest.param("@agent-private please ask @all", ["agent-alpha", "agent-beta"], id="denied-with-all"),
    pytest.param("Please ask @agent-private", ["__no_response__"], id="denied-only"),
])
def test_room_routes_allowed_mentions_and_prepares_one_denial_notice(routing, content, targets):
    routing.deny("agent-private")

    post = routing.post(content)

    assert post.message.metadata["blocked_agents"] == ["agent-private"]
    assert post.message.metadata["target_agents"] == targets
    notice, = post.changes.notices
    assert notice.kind == "agent_access_required"
    assert "agent-private" in notice.text


@pytest.mark.parametrize(("content", "accepts_guests", "targets"), [
    pytest.param("Please ask @pr-reviewer to review with @bots", True, ["pr-reviewer"], id="named-bot"),
    pytest.param("Please ask @bots to review", True, ["__no_response__"], id="no-group-expansion"),
    pytest.param("Please ask @pr-reviewer to review", False, ["__no_response__"], id="denied-named-bot"),
    pytest.param("@pr-reviewer review with @proofreader", True, ["pr-reviewer", "proofreader"], id="two-named-bots"),
])
def test_guest_selects_only_a_named_allowed_agent(routing, content, accepts_guests, targets):
    routing.mode = "passive"
    routing.agents.clear()
    routing.agents.update({name: RoomAgent(name, None, None) for name in ("pr-reviewer", "proofreader")})
    routing.participants = list(routing.agents)
    routing.facts.person = replace(routing.facts.person, guest=True, email=None)
    if not accepts_guests:
        routing.facts.blocked = ["pr-reviewer"]

    post = routing.post(content, source="human:visitor@guest.invalid")

    assert post.message.metadata["target_agents"] == targets
    if not accepts_guests:
        assert "pr-reviewer" in post.message.metadata["blocked_agents"]


@pytest.mark.parametrize("mode, targets", [("proactive", ["agent-beta"]), ("passive", [])])
def test_issue_room_reply_routes_by_conversation_mode(routing, mode, targets):
    room = replace(routing.facts.channel, name="issue-work-existing", response_mode=mode,
                   agents=("agent-beta",))
    routing.reads.people_in_room = set()
    event = Mock(source="human:reviewer@issue.test", payload={"content": "Please ask @agent-beta+ops"}, metadata={})

    actual = run(routing.selection.conversation(
        event, room, ["agent-beta"], defer=False, guest=False, projected=None, blocked=(),
        on_blocked=Mock(), mention_rule=HumanMentionRule.LEADING_FIRST,
    ))

    assert actual == targets


def test_indented_mention_inside_an_html_pre_block_stays_quiet(routing):
    routing.mode = "passive"
    routing.agents.clear()
    routing.agents.update({name: RoomAgent(name, None, None) for name in ("alpha", "beta")})
    routing.participants = list(routing.agents)
    content = "<pre>\n\n    @beta\n\n</pre>"

    post = routing.post(content)

    assert post.message.metadata["target_agents"] == ["__no_response__"]
    assert post.message.payload["content"] == content


@pytest.mark.parametrize("group", ["@all", "@bots"])
@pytest.mark.parametrize("example", [
    pytest.param("`{}`", id="inline"),
    pytest.param("\n```text\n{}\n```", id="fenced"),
])
@pytest.mark.parametrize(("prefix", "targets"), [
    pytest.param("@agent-alpha explain", ["agent-alpha"], id="leading-address"),
    pytest.param("Please explain", ["__no_response__"], id="code-only"),
])
def test_passive_room_ignores_group_examples_in_code(routing, group, example, prefix, targets):
    routing.mode = "passive"
    message = routing.post(f"{prefix} {example.format(group)}")
    assert message.message.metadata["target_agents"] == targets



@pytest.mark.parametrize(("content", "metadata", "targets"), [
    ("Please check with @agent-alpha", {"target_agents": ["agent-beta"]}, ["agent-alpha"]),
    ("@agent-alpha review with @agent-beta", {"mention_rule": "leading_first"}, ["agent-alpha", "agent-beta"]),
])
def test_room_routing_ignores_client_routing_choices(routing, content, metadata, targets):
    post = routing.post(content, **metadata)
    assert post.message.metadata["target_agents"] == targets


@pytest.mark.parametrize("blocked_agents", [["agent-alpha"], True], ids=["list", "boolean"])
def test_machine_human_post_does_not_apply_caller_denials(routing, blocked_agents):
    routing.facts.person = replace(routing.facts.person, email=None, display_name="", scope_checks_mentions=False)

    post = routing.post("@agent-alpha please review", source="human:alice", blocked_agents=blocked_agents)

    assert post.message.source == "human:alice"
    assert "sender_email" not in post.message.payload
    assert post.message.metadata["target_agents"] == ["agent-alpha"]


@pytest.mark.parametrize(("source", "content", "targets"), [
    ("human:user1", "Hello agent!", ["agent-alpha"]),
    ("openagents:agent-alpha", "@agent-beta please review the code", ["__no_response__"]),
    ("openagents:agent-alpha", "Just a status update", ["__no_response__"]),
    ("openagents:agent-beta", "I finished the task.", ["agent-alpha"]),
    ("openagents:agent-beta", "@agent-gamma can you review this?", ["agent-gamma"]),
])
def test_room_without_another_participant_keeps_its_master_or_addressed_agent(routing, source, content, targets):
    routing.only_alpha()
    routing.facts.channel = replace(routing.facts.channel, master_agent="agent-alpha")
    routing.facts.person = replace(routing.facts.person, email=None, display_name="", scope_checks_mentions=False)
    if source == "openagents:agent-beta" and "@agent-gamma" in content:
        routing.agents["agent-gamma"] = RoomAgent("agent-gamma", None, None)
    elif source == "openagents:agent-alpha":
        del routing.agents["agent-beta"]

    assert routing.post(content, source=source).message.metadata["target_agents"] == targets



@pytest.mark.parametrize(("content", "people", "targets"), [
    ('@mia@acme.test can you review?', ['mia@acme.test'], ['__no_response__']),
    ('@agent-alpha draft it, @mia@acme.test reviews', ['mia@acme.test'], ['agent-alpha']),
    ('@all อ่านหน่อย', None, ['agent-alpha']),
    ('@ทุกคน อ่านหน่อย', None, ['__no_response__']),
    ('@everyone read this', None, ['__no_response__']),
    ('@bots ช่วยตามลูกพี่ด้วย', None, ['agent-alpha']),
    ('@บอท ช่วยตามหน่อย', None, ['agent-alpha']),
])
def test_people_and_bot_group_mentions_choose_room_targets(routing, content, people, targets):
    routing.only_alpha()

    post = routing.post(content, mentioned_humans=people)

    assert post.message.metadata["target_agents"] == targets


def test_a_bots_all_does_not_change_its_room_targets(routing):
    from app.business.room_routing import has_bots_all_mention

    assert has_bots_all_mention("@all")
    assert not has_bots_all_mention("@ทุกคน")
    assert not has_bots_all_mention("@everyone")
    routing.only_alpha()
    routing.facts.channel = replace(routing.facts.channel, master_agent="agent-alpha")
    plain = routing.post("done", source="openagents:agent-alpha")

    addressed = routing.post("@all done", source="openagents:agent-alpha")

    assert addressed.message.metadata.get("target_agents") == plain.message.metadata.get("target_agents")
