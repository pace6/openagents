from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from app.business.approval_cards import STATUS_PENDING
from app.business.conversations import Message
from app.business.room_approval import RequestReviewer
from app.business.sharing import (
    RoomRequestAccess, StartRefused, StarterAccess, agent_service_right, directory_hidden_agents, stage_held_work,
)


@dataclass
class Agent:
    agent_name: str = "reviewer"
    status: str = "online"
    owner_email: str = "owner@example.test"


@dataclass
class Room:
    id: str = "room-id"
    name: str = "general"
    status: str = "active"
    owner_email: str = "owner@example.test"
    service_id: str | None = None


class RoomFacts:
    def __init__(self):
        self.calls = []
        self.direct = False
        self.persons = {"owner@example.test", "caller@example.test"}
        self.issuer = None
        self.issue_mode = None
        self.setting = SimpleNamespace(enabled=False, mode="approval")

    def is_guest(self, email):
        return email.endswith("@guest.invalid")

    def personal_agent(self, agent):
        return agent.agent_name == "yumi"

    def personal_room(self, room):
        return room.name == "personal"

    def explicit_act(self, email, agent):
        self.calls.append("explicit")
        return self.direct

    def people(self, room):
        self.calls.append("participants")
        return self.persons

    def has_agent(self, room, agent):
        return True

    def room_grants(self, room, agent, email):
        self.calls.append("room_grants")
        return [SimpleNamespace(rights=["act"], granted_by=self.issuer)] if self.issuer else []

    def request_access_in_room(self, room, agent, email):
        self.calls.append("issue")
        return self.issue_mode

    def room_setting(self, room, owner):
        self.calls.append("settings")
        return self.setting


@pytest.mark.parametrize("direct,issuer,issue,expected,calls", [
    (True, None, None, "yes", ["explicit"]),
    (False, "human:owner@example.test", "no", "yes", ["explicit", "participants", "room_grants"]),
    (False, "human:stranger@example.test", "no", "no", ["explicit", "participants", "room_grants", "issue"]),
    (False, None, None, "approval", ["explicit", "participants", "room_grants", "issue", "settings"]),
])
def test_room_request_precedence(direct, issuer, issue, expected, calls):
    facts = RoomFacts()
    facts.direct, facts.issuer, facts.issue_mode = direct, issuer, issue
    reads = RoomRequestAccess(facts, facts, facts)

    assert reads.room_request_access("workspace", Room(), Agent(), "caller@example.test") == expected
    assert facts.calls == calls


def test_existing_room_removal_and_legacy_mode_do_not_enable_direct_start():
    facts = RoomFacts()
    facts.setting.enabled = True
    reads = RoomRequestAccess(facts, facts, facts)

    assert reads.room_request_access("workspace", Room(), Agent(), "caller@example.test") == "yes"
    facts.persons.remove("caller@example.test")
    assert reads.room_request_access("workspace", Room(), Agent(), "caller@example.test") == "no"
    assert reads.room_request_access("workspace", Room(service_id="service"), Agent(), "caller@example.test") == "no"
    assert reads.room_request_access("workspace", Room(), Agent("yumi"), "owner@example.test") == "no"
    assert reads.room_request_access("workspace", Room(name="personal"), Agent("yumi"), "owner@example.test") == "yes"


class AgentFacts:
    def assistant(self):
        return None

    def owns_resource(self):
        return False

    def grants(self):
        return []

    def shared_in_room(self):
        return True


def test_enabled_room_right_is_distinct_from_direct_start_and_service_act():
    inputs = dict(principal="human", admin=False, visibility=None, right="act", workspace=True, inherit=True)
    facts = AgentFacts()

    room = agent_service_right(facts, kind="agent", include_thread_sharing=True, **inputs)
    direct = agent_service_right(facts, kind="agent", include_thread_sharing=False, **inputs)
    service = agent_service_right(facts, kind="service", include_thread_sharing=True, **inputs)

    assert (room.allowed, room.reason) == (True, "thread_sharing")
    assert (direct.allowed, service.allowed) == (False, False)
    assert directory_hidden_agents([Agent(), Agent("another")], {"reviewer"}, set(), "human", None) == {"another"}


def test_starter_authorization_reads_rules_in_the_order_of_each_entry():
    class Facts:
        def agent(self, workspace, name):
            raise AssertionError("blank agent request is refused before agent lookup")

        def service(self, workspace, key):
            return SimpleNamespace(id=key)

        def service_act(self, workspace, service):
            return False

    operations = StarterAccess(Facts())
    with pytest.raises(StartRefused, match="content is required") as agent:
        operations.authorize_agent_start("workspace", "caller@example.test", "reviewer", " ")
    with pytest.raises(StartRefused, match="You do not have access to this service") as service:
        operations.authorize_service_start("workspace", "caller@example.test", "service", " ")
    assert (agent.value.status, agent.value.detail) == (400, False)
    assert (service.value.status, service.value.detail) == (403, True)


@pytest.mark.asyncio
async def test_held_work_stages_the_card_task_and_notice_and_removes_only_held_recipients():
    calls = []
    task = SimpleNamespace(status="in_progress")

    class Memory:
        def create_held(self, workspace, draft):
            calls.append(("request", draft))
            return SimpleNamespace(
                id="request", channel_name="general", requested_by=draft.agent, kind=draft.kind, action=draft.action,
                details=draft.details, risk=None, required_role="any", assignee_email="owner@example.test",
                policy_requirements=draft.requirements, status=STATUS_PENDING, resolved_by=None,
                resolved_by_role=None, resolved_at=None, note=None, request_event_id=None, resolution_event_id=None,
                expires_at=None, created_at=None,
            )

        def update(self, row, values):
            row.request_event_id = values["request_event_id"]
            calls.append(("receipt", row.request_event_id))

        def linked_task(self, workspace, room):
            assert (workspace, room) == ("workspace", "general")
            return task

        def park(self, row):
            row.status = "need_input"
            calls.append(("park", row))

        def notify(self, workspace, draft, *, after_commit):
            assert task.status == "need_input"
            calls.append(("notice", draft))

    def prepare(workspace, draft):
        return Message("card", workspace.id, "workspace.message.posted", draft.source, draft.target, 1,
                       draft.payload, draft.metadata, draft.visibility)

    async def append(card):
        assert card.metadata["target_agents"] == ["__no_response__"]
        calls.append(("card", card.id))

    memory = Memory()
    message = Message("original", "workspace", "workspace.message.posted", "human:caller", "channel/general", 1,
                      {"content": "Review it"}, {}, "channel")
    await stage_held_work(message, SimpleNamespace(id="workspace"), ["reviewer", "allowed"],
                          [RequestReviewer("reviewer", "Reviewer", "owner@example.test")], append,
                          messages=prepare, tasks=memory, approvals=memory, notifications=memory)

    assert [step for step, _ in calls] == ["request", "receipt", "card", "park", "notice"]
    assert calls[-1][1].action_ref == "request"
    assert task.status == "need_input"
    assert message.metadata["target_agents"] == ["allowed"]
