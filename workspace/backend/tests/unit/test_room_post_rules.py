import asyncio
from dataclasses import replace

import pytest

from app.business.room_messages import RoomNotice
from app.business.room_post_rules import ActiveRoomWorkflow, PostingRoom, RoomAgent, RoomPostingIdentity, RoomPostRules
from tests.unit.test_direct_messages import message


class MemoryRoomFacts:
    def __init__(self):
        self.members = (RoomAgent("writer", "Writer", None), RoomAgent("reviewer", "Reviewer", None))
        self.channel = PostingRoom("room-id", "room", "active", None, False, "workspace", None, None, "writer",
                                   "proactive", "dynamic", None, None, self.members, False)
        self.person = RoomPostingIdentity("alice@example.test", "Alice", False, True, False, False)
        self.blocked = []
        self.trace = []
        self.is_stopped = False
        self.has_completion = False
        self.workflow_agent = None

    def session_revoked(self, message):
        return False

    def reply_requester(self, message):
        return "alice@example.test" if message.metadata.get("in_reply_to") else None

    def guest_agent(self, source):
        return False

    def guest_person(self, source):
        return False

    def failure_report(self, message):
        return message.metadata.get("status_kind") == "failed"

    def identity(self, message):
        return self.person

    def room(self, message):
        return self.channel

    def agents(self):
        return self.members

    def check_private_room(self, message, room, email):
        self.trace.append(("authorize", email))

    def attach_reply(self, message, room):
        self.trace.append(("citation", room.id))

    def service_target(self, message, room, email):
        return "writer"

    def allowed_agents(self, message, room, email, agents):
        return [agent.agent_name for agent in agents if agent.agent_name not in self.blocked], self.blocked

    def blocked_notice(self, room, agent):
        return RoomNotice(agent, "agent_access_required")

    def workflow(self, room):
        return ActiveRoomWorkflow(self.workflow_agent) if self.workflow_agent else None

    def online(self, room):
        return {"writer", "reviewer"}

    def stopped(self, room):
        return self.is_stopped

    def review_handoff(self, message, room):
        return None

    def completion_enabled(self):
        return self.has_completion

    def legacy_router_enabled(self):
        return True

    def addresses_people(self, message):
        return False

    async def director_targets(self, message, room, candidates, identity):
        self.trace.append(("director", room.title))
        return []

    async def conversation_targets(self, message, room, candidates, identity, notices):
        self.trace.append(("conversation", room.status, room.title))
        return [] if self.blocked else None

    async def legacy_targets(self, message, room, identity, *, workflow):
        self.trace.append(("legacy", workflow))
        return ["reviewer"]


@pytest.fixture
def facts():
    return MemoryRoomFacts()


def prepare(facts, source="human:alice@example.test", content="Review OAuth", **metadata):
    event = message(source=source, target="channel/room", visibility="channel")
    event = replace(event, payload={"content": content}, metadata=metadata)
    return asyncio.run(RoomPostRules(facts).prepare(event))


def test_first_human_post_routes_with_the_projected_title_and_active_state(facts):
    facts.channel = replace(facts.channel, status="archived", visibility="private")
    plan = prepare(facts)

    assert facts.trace == [("authorize", "alice@example.test"), ("citation", "room-id"),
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


@pytest.mark.parametrize(("status", "stopped", "will_route"), [
    ("completed", False, True), ("completed", True, False), ("failed", False, False),
])
def test_only_live_correlated_replies_start_completion(facts, status, stopped, will_route):
    facts.is_stopped = stopped
    facts.has_completion = True
    plan = prepare(facts, source="openagents:writer", status_kind=status, in_reply_to="root",
                   orchestration={"agent": "forged"})

    assert plan.route_completion is will_route
    assert plan.message.metadata["target_agents"] == ["__no_response__"]
    assert "orchestration" not in plan.message.metadata
    assert ("legacy", False) not in facts.trace


def test_an_uncorrelated_agent_post_in_a_task_room_still_asks_the_classifier(facts):
    facts.channel = replace(facts.channel, name="task:one")
    plan = prepare(facts, source="openagents:writer")

    assert plan.classify_task
    assert not plan.route_completion
