from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.business.agent_lifecycle import (
    AgentConnection, AgentLifecycle, AgentLifecycleEvent, AgentLifecycleKind, AgentLifecycleRejected,
    HostedRuntimeRemoval,
)


class MemoryWork:
    def __init__(self, trace):
        self.trace = trace

    def open(self):
        self.trace.append("open")

    def commit(self):
        self.trace.append("commit")

    def rollback(self):
        self.trace.append("rollback")


class MemoryWorkspaces:
    def __init__(self, trace):
        self.trace = trace
        self.members = {}
        self.connections = {}
        self.legacy_connections = {}
        self.clash = None
        self.allow_unowned = False
        self.hosted = {}
        self.rooms = {}
        self.events = []
        self.activity = None

    def lock_agent_namespace(self):
        self.trace.append("lock")

    def find_agent(self, name):
        self.trace.append(("read", name))
        return self.members.get(name)

    def name_in_use_by(self, _name):
        return self.clash

    def connection_for(self, token):
        return self.connections.get(token)

    def uses_shared_credential(self, token):
        return token == "shared"

    def find_legacy_connection(self, connection_id):
        return self.legacy_connections.get(connection_id)

    def allows_unowned_connection(self):
        return self.allow_unowned

    def legacy_owner(self):
        return "owner@example.test"

    def record_activity(self, at):
        self.activity = at

    def save_agent(self, agent):
        self.trace.append(("save", agent.agent_name, agent.status))
        self.members[agent.agent_name] = agent

    def save_agent_presence(self, agent):
        self.save_agent(agent)

    def check_session(self, name, session):
        member = self.members.get(name)
        if member and member.session_id and session and session != member.session_id:
            return "session_revoked"
        return None

    def resolve_busy_room(self, name, agent):
        if name == "virtual":
            return f"dm:{agent}"
        return name

    def release_hosted_runtime(self, name):
        self.trace.append(("release", name))
        return self.hosted.pop(name, None)

    def find_master_successor(self):
        return next((agent for agent in self.members.values() if agent.status != "removed"), None)

    def reassign_master(self, removed, successor):
        self.trace.append(("rooms", removed, successor))
        self.rooms = {room: successor if master == removed else master for room, master in self.rooms.items()}

    def append_lifecycle_event(self, event):
        self.trace.append(("event", event.type))
        saved = replace(event, timestamp=45)
        self.events.append(saved)
        return saved


@pytest.fixture
def ports():
    trace = []
    store = MemoryWorkspaces(trace)
    return AgentLifecycle(MemoryWork(trace), store, store), store, trace


def change(kind, agent="helper", **details):
    return AgentLifecycleEvent("event", "workspace", kind, "openagents:helper", "core",
                               15, {"agent_name": agent, **details}, {}, "channel")


def member(**changes):
    return SimpleNamespace(**{
        "agent_name": "helper", "role": "member", "status": "online",
        "owner_email": None, "node_id": None, "agent_type": "codex",
        "session_id": "current", "last_heartbeat": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "presence_state": "working", "busy_channels": ["previous"], "queue_depth": 4,
        **changes,
    })


@pytest.mark.parametrize("name", [" padded", "line\nbreak", 42])
def test_join_rejects_invalid_names_before_taking_the_namespace_lock(ports, name):
    operation, store, trace = ports
    with pytest.raises(AgentLifecycleRejected, match="invalid_agent_name"):
        operation.connect_agent(change(AgentLifecycleKind.JOIN, name), None, rollback_revoked=False)
    assert trace == ["open", "rollback"]
    assert store.events == []


@pytest.mark.parametrize(("carrier", "connection", "reason"), [
    ({"status": "removed"}, None, "agent_removed"),
    ({"node_id": "earlier"}, AgentConnection("new", "owner@example.test"), "agent_connection_mismatch"),
    ({"owner_email": "different@example.test"}, AgentConnection("new", "owner@example.test"), "agent_owner_mismatch"),
    ({}, AgentConnection("new", None), "connection_owner_required"),
])
def test_join_checks_membership_and_connection_before_rotating(ports, carrier, connection, reason):
    operation, store, trace = ports
    store.members["helper"] = member(**carrier)
    store.connections["token"] = connection
    with pytest.raises(AgentLifecycleRejected, match=reason):
        operation.connect_agent(change(AgentLifecycleKind.JOIN), "token", rollback_revoked=False)
    assert trace == ["open", "lock", ("read", "helper"), "rollback"]
    assert store.members["helper"].session_id == "current"
    assert store.events == []


def test_new_join_rejects_an_alias_already_used_by_another_member(ports):
    operation, store, trace = ports
    store.clash = "someone-else"
    with pytest.raises(AgentLifecycleRejected, match="display_name_conflict") as error:
        operation.connect_agent(change(AgentLifecycleKind.JOIN), None, rollback_revoked=False)
    assert error.value.detail == "Agent name 'helper' conflicts with the display name of member 'someone-else'"
    assert trace[-1] == "rollback"


def test_join_uses_only_the_authenticated_or_legacy_migrated_connection(ports):
    operation, store, _ = ports
    token_node = "authenticated-node"
    store.connections["token"] = AgentConnection(token_node, "device-owner@example.test")
    store.legacy_connections["ff0bcaee-3413-460c-b70f-6d133007a80b"] = AgentConnection(
        "ff0bcaee-3413-460c-b70f-6d133007a80b", "legacy-owner@example.test",
    )
    operation.connect_agent(change(AgentLifecycleKind.JOIN, node_id="ignored"), "token", rollback_revoked=False)
    assert (store.members["helper"].node_id, store.members["helper"].owner_email) == (
        token_node, "device-owner@example.test",
    )
    with pytest.raises(AgentLifecycleRejected, match="invalid_connection"):
        operation.connect_agent(change(AgentLifecycleKind.JOIN, "other", node_id="invalid"), "shared",
                                rollback_revoked=False)
    operation.connect_agent(
        change(AgentLifecycleKind.JOIN, "other", node_id="FF0BCAEE-3413-460C-B70F-6D133007A80B"),
        "shared", rollback_revoked=False,
    )
    assert store.members["other"].owner_email == "legacy-owner@example.test"
    operation.connect_agent(change(AgentLifecycleKind.JOIN, "unbound", node_id="ignored"), None, rollback_revoked=False)
    assert store.members["unbound"].node_id is None


def test_connect_and_reconnect_save_receipts_and_keep_the_established_role(ports):
    operation, store, trace = ports
    first = operation.connect_agent(
        change(AgentLifecycleKind.JOIN, role=["invalid"], capabilities=["a", "a", "b", 4], working_dir="a"),
        None, rollback_revoked=False,
    )
    saved = store.members["helper"]
    assert (saved.visibility, saved.status, saved.role, saved.capabilities, saved.owner_email) == (
        "personal", "online", "member", ["a", "b"], "owner@example.test",
    )
    assert first.metadata == {"role": "member", "network_id": "workspace", "session_id": saved.session_id}
    saved.presence_state, saved.busy_channels, saved.queue_depth = "working", ["prior"], 1
    second = operation.connect_agent(
        change(AgentLifecycleKind.JOIN, role="master", capabilities=["c"], agent_type="codex"),
        None, rollback_revoked=False,
    )
    assert second.metadata["session_id"] != first.metadata["session_id"]
    assert (saved.role, saved.agent_type, saved.working_dir, saved.capabilities) == ("member", "codex", "a", ["c"])
    assert (saved.presence_state, saved.busy_channels, saved.queue_depth) == (None, [], 0)
    assert store.activity == saved.last_heartbeat
    assert store.events == [first, second]
    assert trace[-3:] == [("save", "helper", "online"), ("event", AgentLifecycleKind.JOIN), "commit"]


@pytest.mark.parametrize("status", ["online", "removed"])
@pytest.mark.parametrize("raw", [False, True])
def test_stale_or_removed_agent_ping_never_updates_the_member_or_writes_an_event(ports, status, raw):
    operation, store, trace = ports
    saved = member(status=status)
    before = saved.last_heartbeat
    store.members["helper"] = saved
    event = change(AgentLifecycleKind.PING, session_id="stale" if status == "online" else "current")
    if raw:
        with pytest.raises(AgentLifecycleRejected, match="session_revoked"):
            operation.record_agent_presence(event, rollback_revoked=True)
        assert trace[-1] == "rollback"
    else:
        assert operation.record_agent_presence(event, rollback_revoked=False).metadata == {"session_error": "session_revoked"}
        assert trace[-1] == "commit"
    assert (saved.status, saved.last_heartbeat) == (status, before)
    assert saved.presence_state == "working" and store.events == []
    assert not any(isinstance(step, tuple) and step[0] == "save" for step in trace)


def test_heartbeat_preserves_unspecified_fields_and_normalizes_reported_presence(ports):
    operation, store, _ = ports
    saved = member(status="offline")
    store.members["helper"] = saved
    operation.record_agent_presence(
        change(AgentLifecycleKind.PING, presence_state=" WORKING ", busy_channels=[" virtual ", "virtual", 9, "room"]),
        rollback_revoked=False,
    )
    assert (saved.status, saved.presence_state, saved.busy_channels, saved.queue_depth) == (
        "online", "working", ["dm:helper", "room"], 4,
    )
    operation.record_agent_presence(change(AgentLifecycleKind.PING, queue_depth=True), rollback_revoked=False)
    assert saved.queue_depth == 0
    operation.record_agent_presence(change(AgentLifecycleKind.PING), rollback_revoked=False)
    assert (saved.presence_state, saved.busy_channels, saved.queue_depth) == (None, [], 0)
    assert store.events == []


@pytest.mark.parametrize("kind", list(AgentLifecycleKind))
def test_lifecycle_with_no_agent_name_keeps_the_legacy_noop_receipt(ports, kind):
    operation, store, trace = ports
    event = change(kind, None, opaque="legacy")
    match kind:
        case AgentLifecycleKind.JOIN:
            result = operation.connect_agent(event, None, rollback_revoked=False)
        case AgentLifecycleKind.LEAVE:
            result = operation.disconnect_agent(event, rollback_revoked=False)
        case AgentLifecycleKind.REMOVE:
            result = operation.remove_agent(event)
        case AgentLifecycleKind.PING:
            result = operation.record_agent_presence(event, rollback_revoked=False)
    assert result.payload == {"agent_name": None, "opaque": "legacy"}
    assert result.metadata == {}
    assert trace[-1] == "commit"
    assert store.events == ([] if kind == AgentLifecycleKind.PING else [result])


@pytest.mark.parametrize("successor", [None, "next"])
def test_remove_releases_runtime_and_reassigns_master_in_the_same_commit(ports, successor):
    operation, store, trace = ports
    store.members["helper"] = member(role="master")
    store.hosted["helper"] = "hosted-runtime"
    store.rooms = {"owned": "helper", "unrelated": "Someone"}
    if successor:
        store.members[successor] = member(agent_name=successor)
    event = operation.remove_agent(change(AgentLifecycleKind.REMOVE))
    assert store.members["helper"].status == "removed"
    assert store.rooms == {"owned": successor, "unrelated": "Someone"}
    expected = {"removed_agent": "helper", "hosted_agent_id": "hosted-runtime"}
    if successor:
        assert store.members[successor].role == "master"
        expected["new_master"] = successor
    assert event.metadata == expected
    expected_tail = [("rooms", "helper", successor), ("event", AgentLifecycleKind.REMOVE), "commit"]
    if successor:
        expected_tail.insert(0, ("save", successor, "online"))
    assert trace[-len(expected_tail):] == expected_tail


def test_hosted_runtime_without_a_member_is_released_without_an_event(ports):
    operation, store, trace = ports
    store.hosted["orphan"] = "hosted-runtime"
    assert operation.remove_agent(HostedRuntimeRemoval("orphan")) is None
    assert trace == ["open", ("release", "orphan"), "commit"]
    assert store.events == []
