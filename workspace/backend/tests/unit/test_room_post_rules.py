import asyncio
from dataclasses import replace

import pytest

from app.business.room_messages import RoomAddress, RoomNotice, RoomPostMessage, WorkspaceAddress
from app.business.room_post_rules import ActiveRoomWorkflow, RoomAgent, RoomPostingIdentity, RoomPostRules
from app.business.room_routing import HumanMentionRule, human_mention_targets
from tests.unit.shared_facts import MemoryAccess, MemoryAgents, MemoryRooms, agent_value, room_value
from tests.unit.test_direct_messages import message
from tests.unit.test_room_messages import room_posts  # noqa: F401


class MemoryRoomFacts:
    def __init__(self):
        self.members = (RoomAgent("writer", "Writer", None), RoomAgent("reviewer", "Reviewer", None))
        self.channel = room_value("room", id="room-id", visibility="workspace", master_agent="writer",
                                 orchestration_mode="dynamic", agents=("writer", "reviewer"))
        self.person = RoomPostingIdentity("alice@example.test", "Alice", False, True, False, False)
        self.blocked = []
        self.trace = []
        self.is_stopped = False
        self.has_completion = False
        self.workflow_agent = None
        self.revoked = False
        self.guest_is_agent = False
        self.guest_is_person = False
        self.reviewers = None
        self.conversation_result = None
        self.conversation_candidates = None
        self.conversation_deferred = None

    def session_revoked(self, message):
        return self.revoked

    def reply_requester(self, message):
        return "alice@example.test" if message.metadata.get("in_reply_to") else None

    def guest_person(self, source):
        return self.guest_is_person

    def failure_report(self, message):
        return message.metadata.get("status_kind") == "failed"

    def identity(self, message):
        return self.person

    def agents(self):
        self.trace.append("read_agents")
        return self.members

    def attach_reply(self, message, room):
        self.trace.append(("citation", room.id if room else None))

    def service_target(self, message, room, email):
        return "writer"

    def request_modes(self, room, email):
        return {agent.agent_name: "no" if agent.agent_name in self.blocked else "yes" for agent in self.members}

    def hidden_agents(self, email):
        return set(self.blocked)

    def blocked_notice(self, room, agent):
        return RoomNotice(agent, "agent_access_required")

    def workflow(self, room):
        return ActiveRoomWorkflow(self.workflow_agent) if self.workflow_agent else None

    def online(self, room):
        return {"writer", "reviewer"}

    def stopped(self, room):
        return self.is_stopped

    def review_handoff(self, message, room):
        return self.reviewers

    def completion_enabled(self):
        return self.has_completion

    def legacy_enabled(self):
        return True

    def human_request_has_assignee(self, room):
        return True

    async def non_director(self, message, room, candidates, *, projected):
        self.trace.append(("director", room.title))
        return []

    async def conversation(self, message, room, candidates, *, defer, guest, projected, blocked,
                           on_blocked, mention_rule):
        self.trace.append(("conversation", room.status, room.title))
        self.conversation_candidates = candidates
        self.conversation_deferred = defer
        if self.blocked:
            return []
        if defer and self.conversation_result == []:
            message.metadata["routing_deferred"] = {"candidates": candidates}
        return self.conversation_result

    async def route(self, room, message, *, workflow_instruction, projected):
        self.trace.append(("legacy", room.orchestration_mode == "workflow"))
        return ["reviewer"]


class PostingAccess(MemoryAccess):
    def __init__(self, facts):
        super().__init__()
        self.facts = facts

    def can_view_room(self, viewer, room):
        self.facts.trace.append(("authorize", viewer.email))
        self.viewable_rooms.add((viewer, room.name))
        return super().can_view_room(viewer, room)


def posting_rules(facts, selection):
    rooms = MemoryRooms((facts.channel,) if facts.channel else ())
    agents = MemoryAgents((agent_value("writer", guest=True),) if facts.guest_is_agent else ())
    return RoomPostRules(facts, selection, rooms, agents, PostingAccess(facts))


@pytest.fixture
def facts():
    return MemoryRoomFacts()


def prepare(facts, source="human:alice@example.test", content="Review OAuth", *, selection=None,
            message_type="chat", sender_email=None, mentioned_humans=None, **metadata):
    destination = facts.channel.name if facts.channel else "room"
    event = RoomPostMessage(**vars(message(source=source, target=RoomAddress(f"channel/{destination}"), visibility="channel")))
    payload = {"content": content, "message_type": message_type}
    if sender_email:
        payload["sender_email"] = sender_email
    if mentioned_humans is not None:
        payload["mentioned_humans"] = mentioned_humans
    event = replace(event, payload=payload, metadata=metadata)
    return asyncio.run(posting_rules(facts, selection if selection is not None else facts).prepare(event))


@pytest.mark.parametrize("target", ["core", "channel/", "human:", "openagents:"])
def test_bare_or_incomplete_message_target_is_refused_before_routing(facts, target):
    address = RoomAddress(target) if target.startswith("channel/") else WorkspaceAddress(target)
    event = RoomPostMessage(**vars(message(target=address, visibility="direct")))

    with pytest.raises(ValueError) as refused:
        asyncio.run(posting_rules(facts, facts).prepare(event))

    assert str(refused.value) == "target must be a room (channel/…), a person (human:…) or a bot (openagents:…)"
    assert not facts.trace


def test_unaddressed_human_todo_gets_the_no_response_sentinel(facts):
    event = RoomPostMessage(**vars(message(target=RoomAddress("channel/room"),
                                           payload={"message_type": "todos"})))

    plan = asyncio.run(posting_rules(facts, facts).prepare(event))

    assert plan.message.metadata["target_agents"] == ["__no_response__"]


def test_unaddressed_human_chat_without_a_room_leaves_target_agents_absent(facts):
    facts.channel = None

    plan = prepare(facts)

    assert "target_agents" not in plan.message.metadata


def test_first_human_post_routes_with_the_projected_title_and_active_state(facts):
    facts.channel = replace(facts.channel, status="archived", visibility="private")
    plan = prepare(facts)

    assert facts.trace == ["read_agents", ("authorize", "alice@example.test"), ("citation", "room-id"),
                           ("conversation", "active", "Review OAuth"), ("legacy", False)]
    assert plan.changes.unarchive
    assert plan.changes.title == "Review OAuth"
    assert plan.changes.posting_person == "alice@example.test"
    assert plan.changes.agents_to_join == ("reviewer",)
    assert plan.message.payload["sender_display_name"] == "Alice"
    assert plan.message.metadata["thread_unarchived"] is True


def test_a_denied_mention_does_not_wake_the_other_room_agent(facts):
    facts.blocked = ["writer"]
    plan = prepare(facts, content="Could @writer check this?")

    assert plan.message.metadata["target_agents"] == ["__no_response__"]
    assert plan.message.metadata["blocked_agents"] == ["writer"]
    assert plan.changes.notices == (RoomNotice("writer", "agent_access_required"),)
    assert not plan.changes.agents_to_join


@pytest.mark.parametrize(("content", "beta_in_room"), [
    pytest.param('@agent-alpha follow up on "@agent-beta"', False, id="quoted-beta"),
    pytest.param("@agent-alpha review with @all", True, id="leading-before-group"),
])
def test_issue_room_staging_prepares_only_the_leading_agent(facts, room_posts, monkeypatch, content, beta_in_room):
    posts, work, _, context = room_posts
    alpha = RoomAgent("agent-alpha", "Alpha", None)
    beta = RoomAgent("agent-beta", "Beta", None)
    facts.members = (alpha, beta)
    participants = (alpha.agent_name, beta.agent_name) if beta_in_room else (alpha.agent_name,)
    destination = "issue-work"
    room = replace(facts.channel, id=destination, name=destination, master_agent=alpha.agent_name,
                   response_mode="passive", agents=participants)

    async def select_targets(message, room, candidates, *, guest, blocked, mention_rule, **context):
        return human_mention_targets(
            message.payload["content"], candidates, set(room.agents),
            response_mode=room.response_mode, guest=guest, blocked_agents=blocked,
            people_only=False, mention_rule=mention_rule,
        )

    facts.channel = room
    monkeypatch.setattr(facts, "conversation", select_targets)
    rules = posting_rules(facts, facts)
    monkeypatch.setattr(posts, "rooms", rules.rooms)
    monkeypatch.setattr(posts, "preparation", rules)
    request = RoomPostMessage(**vars(message(
        target=RoomAddress(f"channel/{destination}"), visibility="channel", payload={"content": content},
    )))
    work.open()
    saved = asyncio.run(posts.stage_message(request, mention_rule=HumanMentionRule.LEADING_FIRST)).message
    assert (saved.target, saved.payload["content"], saved.metadata["target_agents"]) == (
        f"channel/{destination}", content, ["agent-alpha"],
    )
    work.rollback()
    assert [plan.agents_to_join for plan in context.staged] == [("agent-alpha",)]


def test_a_non_director_interjection_only_notifies_the_room(facts):
    facts.channel = replace(facts.channel, director_email="director@example.test")
    plan = prepare(facts)

    assert plan.message.metadata["informational"] is True
    assert plan.message.metadata["director_email"] == "director@example.test"
    assert plan.message.metadata["target_agents"] == ["__no_response__"]
    assert facts.trace[-1] == ("director", "Review OAuth")


def test_workflow_routes_to_the_step_agent(facts):
    facts.workflow_agent = "writer"
    plan = prepare(facts)

    assert plan.message.metadata["target_agents"] == ["writer"]
    assert plan.changes.agents_to_join == ("writer",)
    assert not plan.route_completion


def test_issue_room_human_workflow_step_does_not_route_to_a_bot(facts, monkeypatch):
    """An active human step keeps the original Issue continuation silent."""
    monkeypatch.setattr(facts, "workflow", lambda _: ActiveRoomWorkflow(None))

    plan = prepare(facts, content="@agent-alpha please review")

    assert plan.message.metadata["target_agents"] == ["__no_response__"]


@pytest.mark.parametrize("content, targets", [
    pytest.param("@agent-alpha please review", ["__no_response__"], id="other-agent"),
    pytest.param("> @agent-beta old request\n\n@agent-alpha please review", ["agent-beta"], id="quoted-step-agent"),
    pytest.param("@agent-alpha explain `@bots`", ["agent-beta"], id="workflow-group-reading"),
])
def test_passive_issue_room_routes_only_the_active_workflow_step(facts, monkeypatch, content, targets):
    """The passive room applies the workflow step's original mention rules."""
    agents = (RoomAgent("agent-alpha", "Alpha", None), RoomAgent("agent-beta", "Beta", None))
    facts.members = agents
    facts.channel = replace(facts.channel, response_mode="passive", agents=tuple(agent.agent_name for agent in agents))
    facts.workflow_agent = "agent-beta"

    async def conversation(message, room, candidates, *, guest, blocked, mention_rule, **context):
        return human_mention_targets(
            message.payload["content"], candidates, set(room.agents),
            response_mode=room.response_mode, guest=guest, blocked_agents=blocked, people_only=False,
            mention_rule=mention_rule,
        )

    monkeypatch.setattr(facts, "conversation", conversation)
    plan = prepare(facts, content=content)

    assert plan.message.metadata["target_agents"] == targets


def test_issue_room_keeps_a_director_notice_for_a_denied_agent(facts):
    """The non-director's denied Issue mention remains informational and silent."""
    facts.members = (RoomAgent("agent-alpha", "Alpha", None),)
    facts.channel = replace(facts.channel, response_mode="passive", director_email="owner@issue.test",
                            agents=("agent-alpha",))
    facts.blocked = ["agent-alpha"]

    plan = prepare(facts, source="human:reviewer@issue.test", content="@agent-alpha please review")

    assert plan.message.metadata["blocked_agents"] == ["agent-alpha"]
    assert plan.message.metadata["informational"] is True
    assert plan.message.metadata["target_agents"] == ["__no_response__"]


@pytest.mark.parametrize(("status", "stopped", "will_route"), [
    ("completed", False, True), ("completed", True, False), ("failed", False, False),
])
def test_only_live_correlated_replies_start_completion(facts, status, stopped, will_route):
    facts.is_stopped = stopped
    facts.has_completion = True
    plan = prepare(facts, source="openagents:writer", status_kind=status, in_reply_to="root",
                   orchestration={"agent": "forged"}, requester_email="spoofed@acme.test")

    assert plan.route_completion is will_route
    # A reply cannot choose its requester: it gets the requester of the request it answers.
    assert plan.message.metadata["requester_email"] == "alice@example.test"
    assert plan.message.metadata["target_agents"] == ["__no_response__"]
    assert "orchestration" not in plan.message.metadata
    assert ("legacy", False) not in facts.trace


@pytest.mark.parametrize("metadata", [
    pytest.param({}, id="uncorrelated"),
    pytest.param({"status_kind": "completed", "in_reply_to": "root"}, id="completed-reply"),
])
def test_an_agent_post_in_a_task_room_still_asks_the_classifier(facts, metadata):
    facts.channel = replace(facts.channel, name="task:one")
    plan = prepare(facts, source="openagents:writer", **metadata)

    assert plan.classify_task
    assert not plan.route_completion


@pytest.mark.parametrize(("source", "targets"), [
    ("human:alice@example.test", ["yumi"]),
    ("system:watch", ["yumi"]),
    ("openagents:writer", ["__no_response__"]),
    ("system:timer", ["__no_response__"]),
])
def test_personal_room_only_routes_people_and_watch_wakes_to_yumi(facts, source, targets):
    facts.channel = replace(facts.channel, personal=True)
    plan = prepare(facts, source=source)

    assert plan.message.metadata["target_agents"] == targets
    assert not plan.changes.agents_to_join
    assert not any(isinstance(step, tuple) and step[0] in ("conversation", "legacy") for step in facts.trace)


def test_service_room_does_not_auto_title_or_join(facts):
    facts.channel = replace(facts.channel, service_id="service", status="archived")
    plan = prepare(facts)

    assert plan.message.metadata["target_agents"] == ["writer"]
    assert plan.check_archive and not plan.check_title
    assert plan.changes.title is None and plan.changes.posting_person is None
    assert not plan.changes.agents_to_join


def test_room_removes_builtin_mention_from_targets_and_explains_it(facts):
    facts.members += (RoomAgent("yumi", "Yumi", "cloud:openagents"),)
    facts.channel = replace(facts.channel, agents=tuple(agent.agent_name for agent in facts.members))
    facts.conversation_result = []
    plan = prepare(facts, content="@yumi, could you check?")

    assert plan.message.metadata["target_agents"] == ["__no_response__"]
    assert facts.conversation_candidates == ["writer", "reviewer"]
    [notice] = plan.changes.notices
    assert notice.kind == "builtin_not_in_thread"
    assert "yumi is a personal assistant" in notice.text


@pytest.mark.parametrize(("source", "flag", "metadata"), [
    ("openagents:writer", "guest_is_agent", {}),
    ("human:guest@guest.invalid", "guest_is_person", {"share_hold": True}),
    ("openagents:writer", None, {"status_kind": "failed"}),
    ("openagents:writer", "revoked", {}),
])
def test_room_early_returns_do_not_read_candidates_or_route(facts, source, flag, metadata):
    if flag:
        setattr(facts, flag, True)
    plan = prepare(facts, source=source, **metadata)

    assert facts.trace == []
    assert not plan.route_completion and not plan.classify_task
    if flag == "revoked":
        assert plan.message.metadata["session_error"] == "session_revoked"
        assert "target_agents" not in plan.message.metadata
    else:
        assert plan.message.metadata["target_agents"] == ["__no_response__"]


def test_routine_post_keeps_the_routine_roster(facts):
    facts.channel = replace(facts.channel, name="routines:writer")
    plan = prepare(facts, content="@reviewer check this")

    assert plan.message.metadata["target_agents"] == ["reviewer"]
    assert not plan.changes.agents_to_join and not plan.changes.drop_no_response_member


def test_explicit_agent_handoff_joins_the_target_and_drops_the_sentinel(facts):
    facts.channel = replace(facts.channel, agents=(facts.members[0].agent_name, "__no_response__"))
    plan = prepare(facts, source="openagents:writer", explicit_targets=["reviewer"])

    assert plan.message.metadata["target_agents"] == ["reviewer"]
    assert plan.changes.agents_to_join == ("reviewer",)
    assert plan.changes.drop_no_response_member


def test_people_only_post_wakes_no_agent(facts):
    plan = prepare(facts, content="@alice@example.test can you review?")
    assert plan.message.metadata["target_agents"] == ["__no_response__"]
    assert ("legacy", False) not in facts.trace


def test_review_handoff_targets_reviewers_without_the_legacy_router(facts):
    facts.reviewers = ["reviewer"]
    plan = prepare(facts, source="openagents:writer")
    assert plan.message.metadata["target_agents"] == ["reviewer"]
    assert ("legacy", False) not in facts.trace


def test_legacy_workflow_mode_uses_its_router_even_for_an_explicit_handoff(facts):
    facts.channel = replace(facts.channel, orchestration_mode="workflow")
    plan = prepare(facts, source="openagents:reviewer", explicit_targets=["writer"])
    assert plan.message.metadata["target_agents"] == ["reviewer"]
    assert ("legacy", True) in facts.trace


@pytest.mark.parametrize("defer", [False, True])
def test_conversation_result_takes_precedence_over_the_legacy_router(facts, defer):
    facts.person = replace(facts.person, defer_routing=defer)
    facts.conversation_result = [] if defer else ["writer"]
    plan = prepare(facts)

    assert facts.conversation_deferred == defer
    assert ("legacy", False) not in facts.trace
    assert plan.message.metadata["target_agents"] == (["__no_response__"] if defer else ["writer"])
    assert ("routing_deferred" in plan.message.metadata) == defer
