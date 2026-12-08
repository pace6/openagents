from types import SimpleNamespace as Record

import pytest

from app.business.room_routing import (
    HumanMentionRule,
    director_rule,
    explicit_agent_targets,
    explicit_human_mentions,
    extract_leading_mention,
    extract_mentions,
    fallback_targets,
    has_response_mode,
    human_mention_targets,
    named_agent_recipient,
)


def test_room_mentions_keep_order_and_reject_email_addresses():
    known = ["worker", "reviewer"]
    assert extract_mentions("@worker @stranger @reviewer", known) == known
    assert extract_leading_mention("  @worker please check", known) == "worker"
    assert extract_leading_mention("@worker@example.test", known) is None
    assert explicit_human_mentions("`@reviewer` @worker@example.test 你好@reviewer @worker", known) == [
        "reviewer", "worker",
    ]


@pytest.mark.parametrize(("content", "options", "targets"), [
    ("@reviewer and @worker @reviewer please check", {}, ["reviewer", "worker"]),
    ("@worker review with @reviewer", {}, ["worker", "reviewer"]),
    ("@worker and@reviewer please check", {}, ["worker"]),
    ("Please ask @reviewer and @worker", {}, ["reviewer", "worker"]),
    ("@worker ask @all to read", {"people_only": True}, ["worker", "reviewer"]),
    ("@worker ask @bots to read", {}, ["worker", "reviewer"]),
    ("Please ask @reviewer and @all", {"people_only": True}, ["reviewer", "worker"]),
    ("Please ask @reviewer and @bots", {}, ["reviewer", "worker"]),
    ("Please ask @reviewer and @bots", {"guest": True}, ["reviewer"]),
    ("@worker review with @private", {"blocked_agents": ["private"]}, ["worker"]),
    ("Please ask @worker and @private", {"blocked_agents": ["private"]}, ["worker"]),
    ("Please ask @private", {"blocked_agents": ["private"]}, []),
    ("Please take a look", {"response_mode": "passive"}, []),
    ("Please ask @reviewer", {"response_mode": "passive"}, ["reviewer"]),
    ("Hello team", {"people_only": True}, []),
    ("Please take a look", {}, None),
])
def test_human_mention_targets(content, options, targets):
    facts = dict(response_mode="proactive", guest=False, blocked_agents=[], people_only=False)
    facts.update(options)
    assert human_mention_targets(
        content, ["worker", "reviewer", "private", "other-room"], {"worker", "reviewer"}, **facts,
    ) == targets


@pytest.mark.parametrize("content, blocked, targets", [
    pytest.param("Please ask @agent-alpha+ops\n\n> See`x`@agent-beta", (), [], id="suffix-and-quote"),
    pytest.param("Please ask @agent-alpha and @bots", (), ["agent-alpha", "agent-beta"], id="group-bots"),
    pytest.param("Please ask @agent-alpha and @all", (), ["agent-alpha", "agent-beta"], id="group-all"),
    pytest.param("@agent-alpha review with @all", (), ["agent-alpha"], id="leading-overrides-group"),
    pytest.param("@agent-beta @agent-alpha please review", (), ["agent-beta", "agent-alpha"], id="leading-order"),
    pytest.param("> @agent-beta old request\n\n@agent-alpha @agent-beta please review", (),
                 ["agent-beta", "agent-alpha"], id="quoted-order"),
    pytest.param("Please ask @agent-alpha and @agent-beta+ops", (), ["agent-alpha"], id="room-handle-suffix"),
    pytest.param("Please ask @agent-alpha+ops and @agent-beta", ("agent-beta",), [], id="blocked-nonleading"),
])
def test_issue_room_leading_mentions(content, blocked, targets):
    """Existing Issue rooms use the legacy leading-mention and group order."""
    agents = ["agent-alpha", "agent-beta"]
    assert human_mention_targets(
        content, agents, set(agents), response_mode="passive", guest=False, blocked_agents=blocked,
        people_only=False, mention_rule=HumanMentionRule.LEADING_FIRST,
    ) == targets


def test_agent_targets_distinguish_unspecified_and_explicitly_silent():
    message = Record(source="openagents:worker", metadata={})
    known = ["worker", "reviewer", "personal"]
    assert explicit_agent_targets(message, "I finished.", known) is None
    assert explicit_agent_targets(message, "@personal please verify", known, {"personal"}) == []
    assert explicit_agent_targets(message, "@reviewer please verify", known) == ["reviewer"]
    message.metadata["explicit_targets"] = ["reviewer", "worker", "unknown"]
    assert explicit_agent_targets(message, "", known) == ["reviewer"]


def test_room_fallback_keeps_the_primary_agent_and_online_order_rules():
    room = Record(master_agent="worker", participants=[Record(agent_name="worker"), Record(agent_name="reviewer")])
    person = Record(source="human:alice@example.test")
    worker = Record(source="openagents:worker")
    assert fallback_targets(person, room, ["reviewer"], {"worker"}) == ["reviewer"]
    assert fallback_targets(person, room, [], {"reviewer"}) == ["worker"]
    assert fallback_targets(worker, room, [], {"reviewer"}) == []
    room.master_agent = None
    assert fallback_targets(person, room, [], {"reviewer"}) == ["reviewer"]
    assert fallback_targets(person, room, [], set()) == ["worker"]


def test_named_recipient_requires_an_unambiguous_salutation():
    members = [Record(agent_name="code-reviewer", display_name="Casey")]
    assert named_agent_recipient("Code reviewer, please check this.", members) == "code-reviewer"
    assert named_agent_recipient("I asked Casey about it yesterday.", members) is None
    assert named_agent_recipient("Hi Casey, please check.", members, ["Casey"]) is None


def test_directors_and_job_rooms_keep_their_existing_routing_rules():
    person = Record(source="human:alice@example.test")
    room = Record(name="shared", director_email="owner@example.test")
    assert has_response_mode(room)
    assert director_rule(person, room, [], "alice@example.test") == "informational"
    assert director_rule(person, room, ["reviewer"], "alice@example.test") == "non_director"
    assert director_rule(person, room, [], "owner@example.test") is None
    room.name = "task:42"
    assert not has_response_mode(room)
    assert director_rule(person, room, ["reviewer"], "alice@example.test") is None
