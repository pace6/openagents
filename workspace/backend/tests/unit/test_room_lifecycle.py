"""Room operations exercised through in-memory driven ports."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.business.access import Principal
from app.business.room_lifecycle import RoomLifecycle, RoomLifecycleRejected, can_manage_room
from app.business.rooms import (
    RoomLifecycleEvent, RoomLifecycleKind, RoomSettingsCaller, RoomSettingsChanges, RoomSettingsRefused, RoomSettingsTarget,
)
from app.business.shared_facts import Room
from tests.unit.shared_facts import MemoryAccess, MemoryAgents, MemoryRooms, agent_value


class MemoryWork:
    def __init__(self):
        self.mutations = 0
        self.marked = False
        self.commits = 0
        self.rollbacks = 0

    def open(self):
        self.mutations = 0
        self.marked = False

    def write(self):
        assert self.mutations > 0
        self.marked = True

    def commit(self):
        assert self.mutations > 0 and self.marked
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class MemoryRoomWrites(MemoryRooms):
    def __init__(self, work, agents):
        super().__init__()
        self.work = work
        self.workspace_agents = agents
        self.agents = {}
        self.people = {}
        self.events = []

    def room(self, name, *, lock=False):
        room = super().room(name, lock=lock)
        if room is None:
            return None
        agents = tuple(self.agent_names(room.id))
        return replace(room, agents=agents,
                       personal=bool(room.owner_email and set(agents) - {"__no_response__"} == {"yumi"} and self.workspace_agents.builtin_assistant()))

    def create(self, draft):
        room = replace(room_value(draft.name, owner=draft.owner_email, master=draft.master_agent,
                                  visibility=draft.visibility), id="created", title=draft.title,
                       title_manually_set=draft.title_manually_set, director_email=draft.director_email)
        self.rooms[room.name] = room
        self.work.mutations += 1
        return room

    def agent_names(self, room):
        return self.agents.get(room, [])

    def agent_membership(self, room, name):
        if name in self.agent_names(room):
            return SimpleNamespace(channel_id=room, agent_name=name)
        return None

    def human_emails(self, room):
        return self.people.get(room, set())

    def add_person(self, room, email, *, flush=False):
        self.people.setdefault(room, set()).add(email)
        self.work.mutations += 1

    def add_agent(self, room, name, *, flush=False):
        self.agents.setdefault(room, []).append(name)
        self.work.mutations += 1

    def remove_agent(self, member):
        self.agents[member.channel_id].remove(member.agent_name)
        self.work.mutations += 1

    def save_master(self, room, master):
        self.rooms[room] = replace(self.rooms[room], master_agent=master)
        self.work.mutations += 1

    def save_owner(self, room, email, *, add_to_roster):
        self.rooms[room] = replace(self.rooms[room], owner_email=email)
        if add_to_roster:
            self.add_person(room, email)
        self.work.mutations += 1

    def save_settings(self, room, settings):
        self.rooms[room] = replace(self.rooms[room], **{k: v for k, v in settings.items() if k != "icon"})
        self.work.mutations += 1

    def append_lifecycle_event(self, event):
        self.work.mutations += 1
        saved = replace(event, timestamp=50)
        self.events.append(saved)
        return saved


class MemoryRoomAccess(MemoryAccess):
    def __init__(self):
        super().__init__()
        self.collaborators = []
        self.groups = set()
        self.grants = []
        self.agents = MemoryAgents()
        self.participant = Principal("machine")
        self.workspace_people = set()

    def workspace_member(self, email):
        return email in self.workspace_people

    def available_groups(self, ids):
        return self.groups.intersection(ids)

    def ensure_collaborator(self, email, source):
        self.collaborators.append((email, source))

    def grant_room(self, room, group_id, granted_by):
        self.grants.append((room, group_id, granted_by))

    def identify(self, source, token, bearer):
        return self.participant


class MemoryTransferNotices:
    """Records each notice with the commits made before it; can fail like a broken notice."""

    def __init__(self, work):
        self.work = work
        self.sent = []
        self.fail = False

    def notify(self, workspace, draft, *, after_commit=None):
        self.sent.append((draft.recipient_email, self.work.commits))
        self.work.mutations += 1
        if self.fail:
            raise RuntimeError("notification unavailable")


@pytest.fixture
def ports():
    work = MemoryWork()
    access = MemoryRoomAccess()
    rooms = MemoryRoomWrites(work, access.agents)
    access.notices = MemoryTransferNotices(work)
    operation = RoomLifecycle(work, rooms, access, access, access, access.agents, access,
                              icons=None, notifications=access.notices)
    return operation, work, rooms, access


def change(kind, payload, *, source="human:owner", metadata=None):
    return RoomLifecycleEvent("event-abc", "workspace", kind, source, "core", 10, payload, metadata or {}, "network")


def room_value(name="room", *, owner="owner@example.test", master=None, visibility="public", allows_add=True):
    return Room(name=name, id=name, title=None, title_manually_set=False, status="active", visibility=visibility,
                personal=False, owner_email=owner, master_agent=master, director_email=None,
                members_can_add_agents=allows_add, service_id=None, response_mode="proactive",
                orchestration_mode="dynamic", orchestration_instruction=None, agents=(), created_at=None,
                last_event_at=None)


@pytest.mark.parametrize(("creation", "status"), [
    pytest.param({"participants": ["helper"]}, None, id="missing-agent"),
    pytest.param({"participants": ["helper"]}, "removed", id="removed-agent"),
    pytest.param({"participants": ["helper"]}, "online", id="room-sharing-only"),
    pytest.param({"master": "helper"}, None, id="master-only"),
])
def test_room_create_check_refuses_an_agent_the_signer_cannot_start_directly(ports, creation, status):
    operation, work, rooms, access = ports
    person = Principal("human", email="mia@acme.test", role="member")
    if status is not None:
        access.agents.agents["helper"] = agent_value("helper", status=status)
        rights = access.usable_agents if status == "removed" else access.room_shared_agents
        rights.add((person, "helper"))

    with pytest.raises(RoomLifecycleRejected, match="You do not have direct access to this agent"):
        operation.check_room_create(person, creation)

    assert not rooms.rooms and not rooms.events and work.commits == 0


def test_room_create_check_uses_the_signer_as_creator_and_owner(ports):
    operation, work, rooms, _ = ports
    person = Principal("human", email="mia@acme.test", role="member")
    request = {"name": "bound-creator", "creator_email": "adam@acme.test", "owner_email": "adam@acme.test"}

    checked = operation.check_room_create(person, request)

    assert checked == {**request, "creator_email": person.email, "owner_email": person.email}
    assert not rooms.rooms and not rooms.events and work.commits == 0


def test_room_create_saves_its_initial_roster_and_group_access_in_one_commit(ports):
    operation, work, rooms, access = ports
    access.groups.add("in-this-workspace")
    event = operation.create_room(change(RoomLifecycleKind.CREATE, {
        "title": "Draft", "title_manually_set": True,
        "creator_email": "Creator@Example.Test", "owner_email": "Owner@Example.Test",
        "participants": ["helper", "__no_response__"],
        "human_participants": [" guest@example.test ", "invalid-address"],
        "groups": ["in-this-workspace", "other-workspace"],
    }))
    saved = rooms.rooms["channel-event-ab"]
    assert event.target == "channel/channel-event-ab"
    assert event.visibility == "network"
    assert event.metadata == {"channel_id": "created", "channel_name": saved.name,
                              "visibility": "private", "owner_email": "owner@example.test"}
    assert (saved.director_email, saved.title_manually_set) == ("creator@example.test", True)
    assert rooms.agents[saved.id] == ["helper"]
    assert rooms.people[saved.id] == {"creator@example.test", "owner@example.test", "guest@example.test"}
    assert access.collaborators == [("guest@example.test", "human:owner")]
    assert access.grants == [(saved.name, "in-this-workspace", "creator@example.test")]
    assert rooms.events == [event] and work.commits == 1


def test_room_create_uses_the_explicit_director_instead_of_the_creator(ports):
    operation, _, rooms, _ = ports

    operation.create_room(change(RoomLifecycleKind.CREATE, {
        "name": "handed", "title": "handed", "sender_email": "ned@acme.test",
        "director_email": "mia@acme.test", "participants": ["agent-alpha"], "visibility": "public",
    }, source="human:ned"))

    assert rooms.rooms["handed"].director_email == "mia@acme.test"


@pytest.mark.parametrize(("payload", "expected", "metadata"), [
    ({"name": "assistant-note-v1-7c3a8f91-example"}, "reserved_channel_forbidden", {}),
    ({"participants": ["yumi"]}, "personal assistant", {}),
    ({"resume_from": "private", "creator_email": "outsider@example.test"}, "private_resume", {}),
    ({"resume_from": "private", "creator_email": "owner@example.test",
      "human_participants": ["outsider@example.test"]}, "private_resume", {}),
    ({"name": "rolled-back-room"}, "session_revoked", {"session_error": "session_revoked"}),
])
def test_room_create_does_not_save_a_refused_room(ports, payload, expected, metadata):
    operation, work, rooms, _ = ports
    rooms.workspace_agents.agents["yumi"] = agent_value("yumi", builtin_assistant=True)
    rooms.rooms["private"] = room_value("private", visibility="private")
    rooms.people["private"] = {"owner@example.test"}
    with pytest.raises(RoomLifecycleRejected, match=expected):
        operation.create_room(change(RoomLifecycleKind.CREATE, payload, metadata=metadata))
    if not metadata:
        assert list(rooms.rooms) == ["private"] and rooms.events == []
    assert work.commits == 0 and work.rollbacks == 1


def test_room_creation_can_stage_in_a_parents_transaction(ports):
    operation, work, rooms, _ = ports
    event = operation.stage_create_room(change(RoomLifecycleKind.CREATE, {"name": "task-room"}, source="openagents:worker"))
    assert rooms.rooms["task-room"].visibility == "public"
    assert work.marked and work.commits == 0 and rooms.events == [event]


@pytest.mark.parametrize("has_master", [False, True], ids=["first-agent", "existing-master"])
def test_repeat_and_incomplete_membership_changes_still_append_events(ports, has_master):
    operation, work, rooms, _ = ports
    agent = "a-agent" if has_master else "new"
    room = "roster-room" if has_master else "room"
    rooms.rooms[room] = room_value(room, master="z-agent" if has_master else None)
    if has_master:
        rooms.agents[room] = ["z-agent", agent]
    addition = change(RoomLifecycleKind.ADD, {"channel": room, "agent_name": agent}, source=f"openagents:{agent}")
    calls = [(operation.add_member, addition), (operation.add_member, addition)]
    if has_master:
        incomplete = change(RoomLifecycleKind.ADD, {"channel": room}, source=f"openagents:{agent}")
        leave = change(RoomLifecycleKind.REMOVE, {"channel": room, "agent_name": "z-agent"}, source="openagents:z-agent")
        calls.extend([(operation.add_member, incomplete), (operation.remove_member, leave)])
    else:
        incomplete = change(RoomLifecycleKind.REMOVE, {"channel": room})
        calls.append((operation.remove_member, incomplete))

    receipts = [apply(replace(event, id=f"event-{index}"), None, None)
                for index, (apply, event) in enumerate(calls)]

    assert rooms.agents[room] == [agent]
    assert rooms.rooms[room].master_agent == agent
    assert [e.type for e in rooms.events] == [event.type for _, event in calls]
    assert all(e.target == "core" for e in rooms.events)
    assert len({receipt.id for receipt in receipts}) == len(calls)
    assert work.commits == len(calls)


@pytest.mark.parametrize(("names", "successor"), [(["old", "alpha", "zulu"], "alpha"), (["old"], None)])
def test_removing_the_master_uses_the_first_remaining_member_in_port_order(ports, names, successor):
    operation, work, rooms, _ = ports
    rooms.rooms["room"] = room_value(master="old")
    rooms.agents["room"] = list(names)
    operation.remove_member(change(RoomLifecycleKind.REMOVE, {"channel": "room", "agent_name": "old"}), None, None)
    assert "old" not in rooms.agents["room"]
    assert rooms.rooms["room"].master_agent == successor
    assert len(rooms.events) == 1 and work.commits == 1


def test_raw_transfer_records_only_the_audit(ports):
    operation, work, rooms, _ = ports
    owner = "room-owner@example.test"
    rooms.rooms["hand-off"] = room_value("hand-off", owner=owner)
    audit = replace(change(RoomLifecycleKind.TRANSFER, {"to": "room-member@example.test"},
                           source=f"human:{owner}"), target="channel/hand-off")

    saved = operation.record_transfer(audit)

    assert rooms.rooms["hand-off"].owner_email == owner
    assert rooms.events == [saved] and saved.payload == audit.payload
    assert work.commits == 1


def settings_owner(access):
    owner = Principal("human", "owner@example.test", "member")
    access.viewable_rooms.add((owner, "room"))
    return RoomSettingsCaller(owner, False, "Owner")


@pytest.mark.parametrize(("workspace_token", "notice_fails", "commits_before_notice", "audited"), [
    pytest.param(True, False, 1, True, id="audited"),
    pytest.param(False, False, 0, False, id="sign-in-only-workspace-unaudited"),
    pytest.param(True, True, 1, True, id="notice-fails-after-the-audited-commit"),
])
def test_transfer_saves_the_owner_and_audits_it_when_the_workspace_credential_allows(
        ports, workspace_token, notice_fails, commits_before_notice, audited):
    operation, work, rooms, access = ports
    rooms.rooms["room"] = room_value()
    access.workspace_people.add("next@example.test")
    access.notices.fail = notice_fails
    caller = settings_owner(access)
    target = RoomSettingsTarget("workspace", "room", workspace_token, True)
    changes = RoomSettingsChanges(owner_email="Next@example.test")

    if notice_fails:
        with pytest.raises(RuntimeError, match="notification unavailable"):
            operation.update_room_settings(caller, target, changes)
        assert work.rollbacks == 1
    else:
        assert operation.update_room_settings(caller, target, changes) == {"owner_email": "next@example.test"}
    assert rooms.rooms["room"].owner_email == "next@example.test"
    assert rooms.people["room"] == {"next@example.test"}
    assert [audit.payload for audit in rooms.events] == ([{
        "channel": "room", "from": "owner@example.test", "to": "next@example.test", "by": "owner@example.test",
        "forced": False,
    }] if audited else [])
    assert access.notices.sent == [("next@example.test", commits_before_notice)]
    assert work.commits == (1 if notice_fails or not audited else 2)


@pytest.mark.parametrize("visibility", [None, "private"], ids=["owner-only", "with-visibility"])
def test_transfer_to_someone_outside_the_workspace_saves_nothing(ports, visibility):
    operation, work, rooms, access = ports
    rooms.rooms["room"] = room_value()
    target = RoomSettingsTarget("workspace", "room", True, True)
    changes = RoomSettingsChanges(owner_email="outsider@example.test", visibility=visibility)
    with pytest.raises(RoomSettingsRefused, match="The new owner must be a member") as refused:
        operation.update_room_settings(settings_owner(access), target, changes)
    assert refused.value.status == 400
    assert work.commits == 0 and work.rollbacks == 1 and not rooms.events and not access.notices.sent


@pytest.mark.parametrize(("email", "admin", "joined", "allowed"), [
    ("owner@example.test", False, False, True),
    ("other@example.test", True, True, True),
    ("other@example.test", True, False, False),
    ("other@example.test", False, True, False),
    (None, True, False, False),
])
def test_room_management_requires_the_owner_or_a_joined_admin(email, admin, joined, allowed):
    people = {"other@example.test"} if joined else set()
    assert can_manage_room(email, "owner@example.test", is_admin=admin, people=people) is allowed


def actor(*, email=None, owner_email=None, admin=False, agent=False):
    return Principal("agent" if agent else "human", email=email, owner_email=owner_email,
                     role="admin" if admin else None)


@pytest.mark.parametrize(("who", "visible", "roster", "can_add", "agent_access", "allowed"), [
    (actor(email="owner@example.test"), False, set(), False, False, True),
    (actor(email="admin@example.test", admin=True), True, {"admin@example.test"}, False, False, True),
    (actor(email="admin@example.test", admin=True), True, set(), True, True, False),
    (actor(email="guest@example.test"), True, {"guest@example.test"}, True, True, True),
    (actor(email="guest@example.test"), False, {"guest@example.test"}, True, True, False),
    (actor(email="guest@example.test"), True, {"guest@example.test"}, True, False, False),
    (actor(owner_email="someone@example.test", agent=True), True, set(), False, True, False),
])
def test_add_member_uses_room_management_visibility_and_agent_rights(
        ports, who, visible, roster, can_add, agent_access, allowed):
    operation, work, rooms, access = ports
    rooms.rooms["room"] = room_value(allows_add=can_add)
    rooms.people["room"] = roster
    access.participant = who
    if visible:
        access.viewable_rooms.add((who, "room"))
    if agent_access:
        access.usable_agents.add((who, "helper"))
    access.agents.agents["helper"] = agent_value("helper", owner_email="agent-owner@example.test")
    event = change(RoomLifecycleKind.ADD, {"channel": "room", "agent_name": "helper"}, source="openagents:helper")
    if allowed:
        operation.add_member(event, None, None)
        assert rooms.agents["room"] == ["helper"] and work.commits == 1
    else:
        with pytest.raises(RoomLifecycleRejected, match="channel_join_forbidden"):
            operation.add_member(event, None, None)
        assert rooms.events == [] and work.commits == 0


@pytest.mark.parametrize(("source", "provider", "allowed"), [
    ("human:user", None, True), ("openagents:master", None, True),
    ("openagents:joining", None, True), ("openagents:unrelated", "cloud:openagents", True),
    ("openagents:unrelated", "codex", False),
])
def test_machine_room_join_applies_source_and_builtin_manager_rules(ports, source, provider, allowed):
    operation, work, rooms, access = ports
    rooms.rooms["room"] = room_value(master="master")
    if provider:
        access.agents.agents["unrelated"] = agent_value("unrelated", agent_type=provider)
    event = change(RoomLifecycleKind.ADD, {"channel": "room", "agent_name": "joining"}, source=source)
    if allowed:
        operation.add_member(event, None, None)
        assert rooms.agents["room"] == ["joining"] and work.commits == 1
    else:
        with pytest.raises(RoomLifecycleRejected, match="channel_join_forbidden"):
            operation.add_member(event, None, None)
        assert not rooms.events and not work.commits


@pytest.mark.parametrize(("visible", "is_owner", "allowed"), [(True, True, True), (False, True, False), (True, False, False)])
def test_agent_owner_may_remove_their_agent_only_from_a_visible_room(ports, visible, is_owner, allowed):
    operation, work, rooms, access = ports
    rooms.rooms["room"] = room_value(master="old")
    rooms.agents["room"] = ["old", "helper"]
    access.participant = actor(email="person@example.test")
    access.agents.agents["old"] = agent_value(
        "old", owner_email="person@example.test" if is_owner else "other@example.test",
    )
    if visible:
        access.viewable_rooms.add((access.participant, "room"))
    event = change(RoomLifecycleKind.REMOVE, {"channel": "room", "agent_name": "old"})
    if allowed:
        operation.remove_member(event, None, None)
        assert rooms.rooms["room"].master_agent == "helper" and work.commits == 1
    else:
        with pytest.raises(RoomLifecycleRejected, match="channel_leave_forbidden"):
            operation.remove_member(event, None, None)
        assert rooms.rooms["room"].master_agent == "old" and not work.commits


@pytest.mark.parametrize("method", ["add_member", "remove_member"])
def test_routine_room_membership_is_locked_even_if_the_room_does_not_exist(ports, method):
    operation, work, rooms, _ = ports
    event = change(RoomLifecycleKind.ADD if method == "add_member" else RoomLifecycleKind.REMOVE,
                   {"channel": "routines:worker", "agent_name": "worker"})
    with pytest.raises(RoomLifecycleRejected, match="routine_channel_locked"):
        getattr(operation, method)(event, None, None)
    assert rooms.events == [] and work.commits == 0
