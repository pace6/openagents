from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.business.access import (
    DecisionActor, Principal, ScopedMessageCredential, SharedMessageCredential, authorized_message,
)
from app.business.agent_consent import AgentConsent, ConsentRequest, ConsentScope
from app.business.agent_sharing import AgentSharing, SharingRefused, grant_budget, grant_expiry
from app.business.approval_cards import STATUS_APPROVED, STATUS_PENDING, STATUS_REJECTED
from app.business.conversations import Message
from app.business.room_approval import THREAD_KIND, RequestReviewer
from app.business.sharing import (
    GuestLinkFacts, HeldWork, RoomRequestAccess, SharingDecisionRefused, StartRefused, StarterAccess,
    agent_service_right, directory_hidden_agents, stage_held_work,
)
from tests.fakes.issues import MemoryWork
from tests.unit.shared_facts import MemoryAccess, MemoryAgents, MemoryRooms, agent_value, room_value


def Agent(agent_name="reviewer", owner_email="owner@example.test"):
    """A request agent; the one named yumi is the built-in assistant."""
    return agent_value(agent_name, owner_email=owner_email, builtin_assistant=agent_name == "yumi")


def Room(name="general", service_id=None, agents=("reviewer",)):
    """A request room the reviewer is in; the one named personal is a personal room."""
    return room_value(name, id="room-id", owner_email="owner@example.test", service_id=service_id,
                      personal=name == "personal", agents=agents)


class RoomFacts:
    def __init__(self):
        self.calls = []
        self.direct = False
        self.persons = {"owner@example.test", "caller@example.test"}
        self.issuer = None
        self.issue_mode = None
        self.setting = SimpleNamespace(enabled=False, mode="approval")
        self.agent_attached = True
        self.guest_live = False
        self.guest_turns = False
        self.scoped_turns = False
        self.link = None

    def is_guest(self, email):
        return email.endswith("@guest.invalid")

    def explicit_act(self, email, agent):
        self.calls.append("explicit")
        return self.direct

    def people(self, room):
        self.calls.append("participants")
        return self.persons

    def has_agent(self, room, agent):
        return self.agent_attached

    def guest_owner_can_connect(self, room, agent):
        return self.guest_live

    def supports_guest_turns(self, agent):
        return self.guest_turns

    def supports_scoped_turns(self, agent):
        return self.scoped_turns

    def session_link(self, email):
        return self.link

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


def test_unattached_agent_skips_room_grants_and_settings_but_keeps_issue_check():
    facts = RoomFacts()
    facts.issuer = "human:owner@example.test"
    facts.setting.enabled = True
    facts.agent_attached = False
    reads = RoomRequestAccess(facts, facts, facts)

    assert reads.room_request_access("workspace", Room(), Agent(), "caller@example.test") == "no"
    assert facts.calls == ["explicit", "participants", "issue"]
    facts.issue_mode = "approval"
    assert reads.room_request_access("workspace", Room(), Agent(), "caller@example.test") == "approval"


def test_guest_owned_agent_requires_live_connection_and_both_capabilities_for_other_callers():
    facts = RoomFacts()
    reads = RoomRequestAccess(facts, facts, facts)
    owner = "guest-owner@guest.invalid"
    agent = Agent(owner_email=owner)
    room = Room()
    assert reads.room_request_access("workspace", room, agent, owner) == "no"
    facts.guest_live = True
    assert reads.room_request_access("workspace", room, agent, owner) == "yes"
    facts.guest_turns = True
    assert reads.room_request_access("workspace", room, agent, "caller@example.test") == "no"
    facts.scoped_turns = True
    facts.guest_turns = False
    assert reads.room_request_access("workspace", room, agent, "caller@example.test") == "no"
    facts.guest_turns = True
    assert reads.room_request_access("workspace", room, agent, "caller@example.test") == "yes"
    assert facts.calls == []


@pytest.mark.parametrize(("approval_mode", "listed"), [("require", "yes"), ("off", "no")])
def test_guest_requester_needs_live_link_with_turns_and_a_listed_agent(approval_mode, listed):
    facts = RoomFacts()
    reads = RoomRequestAccess(facts, facts, facts)
    requester = "guest-caller@guest.invalid"
    room, agent = Room(agents=()), Agent()
    assert reads.room_request_access("workspace", room, agent, requester) == "no"
    facts.link = GuestLinkFacts("workspace", room.name, False, True, None, approval_mode)
    facts.guest_turns = True
    assert reads.room_request_access("workspace", room, agent, requester) == "no"
    room = Room()
    assert reads.room_request_access("workspace", room, agent, requester) == listed
    facts.guest_turns = False
    assert reads.room_request_access("workspace", room, agent, requester) == "no"
    facts.guest_turns = True
    assert reads.room_request_access("other", room, agent, requester) == "no"
    assert facts.calls == []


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
        def service(self, workspace, key):
            return SimpleNamespace(id=key)

        def service_act(self, workspace, service):
            return False

    # No agent is known, so an agent lookup before the content check would answer 404.
    operations = StarterAccess(Facts(), MemoryAgents(), MemoryAccess())
    caller = Principal("human", email="caller@example.test")
    with pytest.raises(StartRefused, match="content is required") as agent:
        operations.authorize_agent_start("workspace", caller, "reviewer", " ")
    with pytest.raises(StartRefused, match="You do not have access to this service") as service:
        operations.authorize_service_start("workspace", "caller@example.test", "service", " ")
    assert (agent.value.status, agent.value.detail) == (400, False)
    assert (service.value.status, service.value.detail) == (403, True)


class MemoryRequestRooms:
    """Stages the request room, its service link and first post; refuses the stage named in `refuse`."""

    def __init__(self, work, refuse):
        self.work = work
        self.refuse = refuse

    def event_write_allowed(self):
        return True

    def stage_room(self, source, creation, metadata):
        if self.refuse == "room":
            return False
        self.work.stage(("room", creation["name"]))
        return True

    def link_service(self, room, service):
        self.work.stage(("link", room, service))

    def stage_post(self, post):
        if self.refuse == "post":
            return None
        self.work.stage(("post", post.room))
        return SimpleNamespace(message=None, notices=())

    def keep_director(self, room, email):
        self.work.stage(("director", room))


def starter_with_request_rooms(refuse):
    class Facts:
        def service(self, workspace, key):
            return SimpleNamespace(id=key, name="Probe", agent_name="reviewer")

        def service_act(self, workspace, service):
            return True

    work = MemoryWork()
    caller = Principal("human", email="caller@example.test")
    access = MemoryAccess()
    access.usable_agents.add((caller, "reviewer"))
    starter = StarterAccess(Facts(), MemoryAgents([Agent()]), access, work=work,
                            request_rooms=MemoryRequestRooms(work, refuse), rooms=MemoryRooms())
    return starter, work, caller


@pytest.mark.parametrize("refuse,status,message,kept", [
    ("room", 502, "Could not create the request", []),
    ("post", 502, "Request created but could not be delivered", ["room", "link"]),
], ids=["room-refused", "post-refused-keeps-room-and-link"])
def test_service_request_commits_the_room_and_its_link_before_the_first_post(refuse, status, message, kept):
    starter, work, caller = starter_with_request_rooms(refuse)
    with pytest.raises(StartRefused, match=message) as refused:
        starter.start_service_request("workspace", caller, "service-probe", "Please check")
    assert (refused.value.status, refused.value.detail) == (status, True)
    assert [change[0] for commit in work.commits for change in commit] == kept


@pytest.mark.parametrize("refuse,status,message,kept", [
    ("room", 500, "Could not create the thread", []),
    ("post", 500, "Thread created but the first message was rejected", ["room"]),
], ids=["room-refused", "post-refused-keeps-room"])
def test_agent_request_commits_the_room_before_the_first_post(refuse, status, message, kept):
    starter, work, caller = starter_with_request_rooms(refuse)
    with pytest.raises(StartRefused, match=message) as refused:
        starter.start_agent_request("workspace", caller, "reviewer", "Please check", "Sharing kickoff failure probe",
                                    "Caller")
    assert (refused.value.status, refused.value.detail) == (status, False)
    assert [change[0] for commit in work.commits for change in commit] == kept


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


class DecisionMemory(RoomFacts):
    def __init__(self):
        super().__init__()
        self.agent_row = Agent()
        self.room_row = Room()
        self.task = SimpleNamespace(status="need_input")
        self.saved_grants = []
        self.saved_messages = []
        self.commits = 0
        self.flushed = False

    @property
    def shared(self):
        """The shared Rooms and Agents holding this decision's room and agent."""
        return MemoryRooms([self.room_row]), MemoryAgents([self.agent_row])

    def release_people(self, room, issue_request):
        return self.persons

    def attached(self, room, agent):
        return self.agent_attached

    def member(self, workspace, person):
        return person in self.persons

    def room_request_access(self, workspace, room, agent, person):
        return self.setting.mode or "no"

    def grant(self, workspace, scope, room, agent, person, owner, note):
        self.saved_grants.append((scope, agent, person, owner))

    def prepare(self, workspace, draft):
        return Message("decision", workspace.id, "workspace.message.posted", draft.source, draft.target,
                       1, draft.payload, draft.metadata, draft.visibility)

    def message_credential(self, workspace):
        return SharedMessageCredential()

    async def stage(self, workspace, message, *, approved_agent=None, allow_refusal=False):
        self.saved_messages.append((message, approved_agent))
        return True

    def decision_card(self, request, message_id):
        request.resolution_event_id = message_id

    def linked_task(self, workspace, room):
        return self.task

    def resume(self, task):
        task.status = "in_progress"

    def update(self, request, values):
        request.__dict__.update(values)

    def flush(self):
        self.flushed = True

    def write(self):
        assert self.saved_messages

    def commit(self):
        self.commits += 1


CALLER = Principal("human", email="caller@example.test")


def decision_record(kind, status):
    return SimpleNamespace(
        id="request", channel_name="general", requested_by="reviewer", kind=kind, action="Review the report",
        details=None, risk=None, required_role="any", assignee_email="owner@example.test",
        policy_requirements={"share_requester": "caller@example.test", "agent_owner": "owner@example.test",
                             "service_trigger": {"source": "human:caller@example.test", "target": "channel/general",
                                                 "payload": {"sender_email": "caller@example.test", "content": "Review it"}}},
        status=status, resolved_by="owner@example.test", resolved_by_role=None, resolved_at=None, note=None,
        request_event_id="card", resolution_event_id=None, expires_at=None, created_at=None,
    )


class ConsentRequestMemory(DecisionMemory):
    def __init__(self):
        super().__init__()
        self.setting.mode = "no"
        self.requests = {}
        self.room_access = MemoryAccess()
        self.room_access.viewable_rooms.add((CALLER, self.room_row.name))

    def people(self, room):
        return self.persons

    def label(self, email):
        return email

    def owner(self, workspace, agent):
        return self.agent_row.owner_email

    def pending(self, workspace, room, agent, person, scope):
        return self.requests.get((workspace, room, agent, person, scope))

    def create(self, workspace, draft):
        request = decision_record(draft.scope, STATUS_PENDING)
        request.id = f"request-{len(self.requests) + 1}"
        request.channel_name = draft.room
        request.requested_by = draft.agent
        request.action = draft.action
        request.details = draft.details
        request.assignee_email = draft.owner
        request.policy_requirements = {"members": [draft.owner], "share_requester": draft.requester}
        request.request_event_id = None
        self.requests[workspace, draft.room, draft.agent, draft.requester, draft.scope] = request
        return request

    def request_card(self, request, card_id):
        request.request_event_id = card_id

    def notify(self, workspace, draft):
        return None


def test_direct_consent_reuses_the_pending_owner_request_without_a_deadline():
    memory = ConsentRequestMemory()
    operations = AgentConsent(MemoryWork(), memory, memory, memory, memory, memory, memory, *memory.shared,
                              memory.room_access, memory)
    workspace = SimpleNamespace(id="workspace")
    query = ConsentRequest("general", "reviewer", "caller@example.test", ConsentScope.DIRECT, CALLER)

    first = operations.request_agent_access(workspace, query)
    repeated = operations.request_agent_access(workspace, query)

    [saved] = memory.requests.values()
    assert repeated["id"] == first["id"] == saved.id
    assert (first["kind"], first["status"], first["assignee_email"], first["expires_at"]) == (
        ConsentScope.DIRECT, STATUS_PENDING, "owner@example.test", None,
    )


class DirectGrantsMemory:
    def __init__(self, grantee):
        self.member_agent = agent_value("reviewer", owner_email="owner@example.test")
        self.grantee = grantee
        self.grants = set()
        # A direct grant is what makes the agent usable by the grantee.
        self.access = MemoryAccess()

    def member(self, workspace, email):
        return email == self.grantee.email

    def labels(self, people):
        return {person: person for person in people}

    def has_direct_grant(self, workspace, agent, email):
        return (workspace, agent, email) in self.grants

    def grant_agent(self, workspace, agent, email, actor, note):
        self.grants.add((workspace, agent, email))
        self.access.usable_agents.add((self.grantee, agent))

    def revoke_agent(self, workspace, agent, email, actor):
        self.grants.remove((workspace, agent, email))
        self.access.usable_agents.discard((self.grantee, agent))

    def notify(self, workspace, draft):
        return None


def test_only_the_agent_owner_can_grant_and_revoke_and_revoke_stops_new_starts():
    grantee = Principal("human", email="caller@example.test", workspace_id="workspace")
    memory = DirectGrantsMemory(grantee)
    agents = MemoryAgents([memory.member_agent])
    sharing = AgentSharing(MemoryWork(), memory, memory, memory, memory, MemoryRooms(), agents, memory.access)
    starter = StarterAccess(memory, agents, memory.access)
    workspace = SimpleNamespace(id="workspace")
    owner = Principal("human", email="owner@example.test")
    other = Principal("human", email="other-admin@example.test")
    agent = memory.member_agent.agent_name
    body = "Review the report"

    with pytest.raises(SharingRefused) as denied_grant:
        sharing.grant_agent(workspace, other, agent, grantee.email, None)
    assert denied_grant.value.status == 403 and memory.grants == set()

    sharing.grant_agent(workspace, owner, agent, grantee.email, None)
    with pytest.raises(SharingRefused) as denied_revoke:
        sharing.revoke_agent(workspace.id, other, agent, grantee.email)
    assert denied_revoke.value.status == 403
    assert starter.authorize_agent_start(workspace.id, grantee, agent, body) == (memory.member_agent, body)

    sharing.revoke_agent(workspace.id, owner, agent, grantee.email)
    with pytest.raises(StartRefused, match="You do not have access to this agent") as start:
        starter.authorize_agent_start(workspace.id, grantee, agent, body)
    assert start.value.status == 403 and memory.grants == set()


@pytest.mark.parametrize("status", [STATUS_APPROVED, STATUS_REJECTED])
def test_consent_decision_stages_the_result_and_only_approval_stages_a_grant(status):
    memory = DecisionMemory()
    memory.agent_attached = True
    operations = AgentConsent(memory, memory, memory, memory, memory, memory, memory, *memory.shared,
                              MemoryAccess(), memory)
    record = decision_record(ConsentScope.ROOM, status)
    operations.stage_consent_decision(SimpleNamespace(id="workspace"), record,
                                      DecisionActor("owner@example.test", "Owner", "member"))

    expected = [(ConsentScope.ROOM, "reviewer", "caller@example.test", "owner@example.test")]
    assert memory.saved_grants == (expected if status == STATUS_APPROVED else [])
    message, approved_agent = memory.saved_messages[0]
    assert (record.resolution_event_id, memory.commits, approved_agent) == (message.id, 1, None)
    assert "sender_email" not in message.payload
    assert message.payload["approval"]["status"] == status


@pytest.mark.parametrize("status,attached,mode,refused", [
    (STATUS_APPROVED, True, "approval", False),
    (STATUS_APPROVED, False, "approval", True),
    (STATUS_APPROVED, True, "no", True),
    (STATUS_REJECTED, False, "no", False),
])
def test_held_decision_rechecks_current_attachment_and_right_before_releasing(status, attached, mode, refused):
    memory = DecisionMemory()
    memory.agent_attached = attached
    memory.setting.mode = mode
    operations = HeldWork(memory, memory, memory, memory, memory, *memory.shared, memory)
    record = decision_record(THREAD_KIND, status)
    workspace = SimpleNamespace(id="workspace")

    if refused:
        with pytest.raises(SharingDecisionRefused, match="Agent sharing changed") as exc:
            operations.stage_held_decision(workspace, record, "Owner")
        assert exc.value.status == 403
        assert record.resolution_event_id is None
        assert memory.saved_messages == []
        assert not memory.flushed
        assert memory.task.status == "need_input"
        return

    operations.stage_held_decision(workspace, record, "Owner")
    approved = status == STATUS_APPROVED
    (post, target), = memory.saved_messages
    assert record.resolution_event_id == post.id and memory.flushed
    assert post.metadata["target_agents"] == (["reviewer"] if approved else ["__no_response__"])
    assert target == ("reviewer" if approved else None)
    assert memory.task.status == ("in_progress" if approved else "need_input")


def test_scoped_message_credential_only_allows_own_room_and_strips_borrowed_identity():
    message = Message("event", "workspace", "workspace.message.posted", "openagents:guest", "channel/general", 1,
                      {"content": "Reply", "sender_email": "someone@example.test"},
                      {"target_agents": ["another"], "agent_mode": "answer"}, "channel")
    assert authorized_message(message, None) is None
    assert authorized_message(message, ScopedMessageCredential("other", "general")) is None
    assert authorized_message(message, ScopedMessageCredential("guest", "other")) is None
    assert authorized_message(message, SharedMessageCredential()) is message
    allowed = authorized_message(message, ScopedMessageCredential("guest", "general"))
    assert allowed.payload == {"content": "Reply"}
    assert allowed.metadata == {"target_agents": ["__no_response__"], "agent_mode": "answer"}


def test_grant_expiry_interprets_an_offsetless_time_as_utc():
    expires = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)

    assert grant_expiry(expires.replace(tzinfo=None).isoformat()) == expires


def test_grant_budget_refuses_a_negative_amount():
    with pytest.raises(SharingRefused, match="budget must be >= 0") as error:
        grant_budget(-0.01)

    assert error.value.status == 400
