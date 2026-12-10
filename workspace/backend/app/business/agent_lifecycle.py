"""Workspace membership and presence operations for agent runtimes."""

import logging
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Protocol
from uuid import uuid4

from app.business.agent_names import ALLOWED_ROLES, agent_name_problem
from app.business.conversations import UnitOfWork
from app.business.direct_messages import SESSION_REVOKED
from app.business.rooms import RoomStore


logger = logging.getLogger(__name__)
BUILT_IN_REMOVAL = "Yumi is your built-in assistant and cannot be removed"


class AgentLifecycleKind(StrEnum):
    JOIN = "network.agent.join"
    LEAVE = "network.agent.leave"
    REMOVE = "network.agent.remove"
    PING = "network.ping"


AGENT_LIFECYCLE_EVENTS = frozenset(AgentLifecycleKind)


@dataclass(frozen=True)
class AgentLifecycleEvent:
    id: str
    network_id: str
    type: AgentLifecycleKind
    source: str
    target: str
    timestamp: int
    payload: dict | None
    metadata: dict
    visibility: str


@dataclass(frozen=True)
class AgentConnection:
    id: str
    owner_email: str | None


class AgentMembership(Protocol):
    agent_name: str
    agent_type: str | None
    capabilities: list[str] | None
    role: str
    status: str
    owner_email: str | None
    node_id: str | None
    last_heartbeat: datetime | None
    session_id: str | None
    session_started_at: datetime | None
    server_host: str | None
    working_dir: str | None
    presence_state: str | None
    busy_channels: list[str] | None
    queue_depth: int | None


@dataclass(frozen=True)
class AgentJoinFacts:
    member: AgentMembership | None
    credential_connection: AgentConnection | None
    shared_workspace_credential: bool
    legacy_machine_access: bool
    at: datetime


@dataclass(frozen=True)
class ClaimedConnection:
    connection: AgentConnection
    migrated_with_workspace_credential: bool


class ConnectionClaimState(StrEnum):
    INVALID_ID = "invalid_id"


class PresenceRefusal(StrEnum):
    REVOKED_SESSION = "session_revoked"


@dataclass
class ConnectedAgent:
    agent_name: str
    agent_type: str | None
    capabilities: list[str]
    role: str
    owner_email: str | None
    node_id: str | None
    last_heartbeat: datetime
    session_id: str
    session_started_at: datetime
    server_host: str | None
    working_dir: str | None
    status: str = "online"
    visibility: str = "personal"


class AgentLifecycleRejected(Exception):
    def __init__(self, reason: str, detail: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class AmbiguousMasterSuccessor(Exception):
    """More than one remaining member could become the Workspace master."""


@dataclass(frozen=True)
class StreamSetting:
    """allowlisted: the Workspace is on AGENT_STREAM_WORKSPACES (or the list is "*").
    realtime_stream: the Workspace's stored `realtime_stream` setting, as saved."""
    allowlisted: bool
    realtime_stream: object = None


class Workspaces(Protocol):
    def agent_join_facts(self, name: str, token: str | None) -> AgentJoinFacts: ...

    def lookup_connection_claim(self, claimed_id: object) -> ClaimedConnection | ConnectionClaimState | None: ...

    def find_agent(self, name: str) -> AgentMembership | None: ...

    def name_claimed_by(self, name: str) -> str | None: ...

    def agent_for_presence(self, name: str, session: str | None) -> AgentMembership | PresenceRefusal | None: ...

    def legacy_owner(self) -> str | None: ...

    def save_agent(self, agent: AgentMembership | ConnectedAgent, *, activity_at: datetime | None = None) -> None: ...

    def save_agent_presence(self, agent: AgentMembership) -> None: ...

    def resolve_busy_room(self, name: str, agent: str) -> str | None: ...

    def release_hosted_agent(self, agent: str) -> str | None: ...

    def master_candidates(self) -> list[AgentMembership]: ...

    def append_lifecycle_event(self, event: AgentLifecycleEvent) -> AgentLifecycleEvent: ...

    def stream_setting(self, workspace_id: str) -> StreamSetting: ...


class AgentLifecyclePort(Protocol):
    def connect_agent(self, event: AgentLifecycleEvent, token: str | None, *, rollback_revoked: bool
                      ) -> AgentLifecycleEvent: ...

    def disconnect_agent(self, event: AgentLifecycleEvent, *, rollback_revoked: bool) -> AgentLifecycleEvent: ...

    def record_agent_presence(self, event: AgentLifecycleEvent, *, rollback_revoked: bool) -> AgentLifecycleEvent: ...

    def remove_agent(self, event: AgentLifecycleEvent, *, rollback_revoked: bool = False) -> AgentLifecycleEvent: ...

    def release_hosted_agent(self, agent: str) -> None: ...


def apply_presence_detail(member: AgentMembership, payload: dict, resolve_room: Callable[[str, str], str | None]) -> None:
    if (member.agent_type or "").startswith("cloud:"):
        return
    if not any(field in payload for field in ("presence_state", "busy_channels", "queue_depth")):
        member.presence_state = None
        member.busy_channels = []
        member.queue_depth = 0
        return
    if "presence_state" in payload:
        state = payload["presence_state"]
        if isinstance(state, str):
            state = state.strip().lower()
            member.presence_state = state if state in ("idle", "working") else None
        elif state is None:
            member.presence_state = None
    if "busy_channels" in payload:
        raw = payload["busy_channels"]
        if isinstance(raw, list):
            seen = []
            for name in raw:
                if isinstance(name, str) and name.strip() and name not in seen:
                    name = resolve_room(name.strip()[:200], member.agent_name)
                    if name and name not in seen:
                        seen.append(name)
                if len(seen) >= 50:
                    break
            member.busy_channels = seen
        elif raw is None:
            member.busy_channels = []
    if "queue_depth" in payload:
        depth = payload["queue_depth"]
        if isinstance(depth, bool):
            depth = None
        if isinstance(depth, (int, float)):
            member.queue_depth = max(0, int(depth))
        elif depth is None:
            member.queue_depth = 0


class AgentLifecycle:
    def __init__(self, work: UnitOfWork, workspaces: Workspaces, rooms: RoomStore):
        self.work = work
        self.workspaces = workspaces
        self.rooms = rooms

    @contextmanager
    def _transaction(self):
        self.work.open()
        try:
            yield
        except Exception:
            self.work.rollback()
            raise

    def _finish_event(self, event: AgentLifecycleEvent, rollback_revoked: bool, *,
                      presence_saved: bool = False) -> AgentLifecycleEvent:
        saved = event.type != AgentLifecycleKind.PING
        if saved:
            event = self.workspaces.append_lifecycle_event(event)
            self.work.write()
        if rollback_revoked and event.metadata.get("session_error") == "session_revoked":
            raise AgentLifecycleRejected("session_revoked", SESSION_REVOKED)
        if saved or presence_saved:
            self.work.commit()
        return event

    def connect_agent(self, event: AgentLifecycleEvent, token: str | None, *, rollback_revoked: bool
                      ) -> AgentLifecycleEvent:
        payload = event.payload or {}
        name = payload.get("agent_name")
        with self._transaction():
            if not name:
                logger.warning("agent.join missing agent_name in payload")
                return self._finish_event(event, rollback_revoked)
            if problem := agent_name_problem(name):
                raise AgentLifecycleRejected("invalid_agent_name", f"Invalid agent name: {problem}")

            facts = self.workspaces.agent_join_facts(name, token)
            member, now = facts.member, facts.at
            if member and member.status == "removed":
                raise AgentLifecycleRejected("agent_removed")

            connection = facts.credential_connection
            if connection is None and facts.shared_workspace_credential:
                claimed_id = member.node_id if member and member.node_id else payload.get("node_id")
                if claimed_id:
                    claim = self.workspaces.lookup_connection_claim(claimed_id)
                    if claim is ConnectionClaimState.INVALID_ID:
                        raise AgentLifecycleRejected("invalid_connection")
                    if claim is not None and claim.migrated_with_workspace_credential:
                        connection = claim.connection

            node_id = connection.id if connection else None
            if connection and not connection.owner_email and not facts.legacy_machine_access:
                raise AgentLifecycleRejected("connection_owner_required")
            if member and member.node_id and member.node_id != node_id:
                raise AgentLifecycleRejected("agent_connection_mismatch")
            if connection and member and member.owner_email and member.owner_email != connection.owner_email:
                raise AgentLifecycleRejected("agent_owner_mismatch")

            session = uuid4().hex
            raw_caps = payload.get("capabilities")
            capabilities = sorted({cap for cap in raw_caps if isinstance(cap, str)})[:16] if isinstance(raw_caps, list) else []
            agent_type, host, directory = (payload.get(field) for field in ("agent_type", "server_host", "working_dir"))

            if member:
                self._reconnect(member, connection, agent_type, host, directory, capabilities, session, now)
            else:
                clash = self.workspaces.name_claimed_by(name)
                if clash:
                    raise AgentLifecycleRejected("display_name_conflict",
                        f"Agent name '{name}' conflicts with the display name of member '{clash}'")
                role = payload.get("role", "member")
                if not isinstance(role, str) or role not in ALLOWED_ROLES:
                    role = "member"
                member = ConnectedAgent(
                    agent_name=name, agent_type=agent_type, capabilities=capabilities, role=role,
                    owner_email=connection.owner_email if connection else self.workspaces.legacy_owner(),
                    node_id=node_id, last_heartbeat=now, session_id=session, session_started_at=now,
                    server_host=host, working_dir=directory,
                )

            self.workspaces.save_agent(member, activity_at=now)
            self.work.write()
            event.metadata.update(role=member.role, network_id=event.network_id, session_id=session)
            return self._finish_event(event, rollback_revoked)

    def _reconnect(self, member, connection, agent_type, host, directory, capabilities, session, now):
        prior_session = member.session_id
        member.capabilities = capabilities
        member.status = "online"
        member.last_heartbeat = now
        apply_presence_detail(member, {}, self.workspaces.resolve_busy_room)
        member.session_id = session
        member.session_started_at = now
        if agent_type and not member.agent_type:
            member.agent_type = agent_type
        if host:
            member.server_host = host
        if directory:
            member.working_dir = directory
        if connection:
            member.node_id = connection.id
            member.owner_email = connection.owner_email
        if not member.owner_email:
            member.owner_email = self.workspaces.legacy_owner()
        if prior_session and prior_session != session:
            logger.info("Rotated session for %s (prior session revoked)", member.agent_name)

    def disconnect_agent(self, event: AgentLifecycleEvent, *, rollback_revoked: bool) -> AgentLifecycleEvent:
        with self._transaction():
            name = (event.payload or {}).get("agent_name")
            member = self.workspaces.find_agent(name) if name else None
            if member:
                member.status = "offline"
                self.workspaces.save_agent(member)
                self.work.write()
            return self._finish_event(event, rollback_revoked)

    def record_agent_presence(self, event: AgentLifecycleEvent, *, rollback_revoked: bool) -> AgentLifecycleEvent:
        with self._transaction():
            payload = event.payload or {}
            name = payload.get("agent_name")
            target = self.workspaces.agent_for_presence(name, payload.get("session_id")) if name else None
            if target is PresenceRefusal.REVOKED_SESSION or (target and target.status == "removed"):
                event.metadata["session_error"] = "session_revoked"
                logger.info("Rejected heartbeat for %s in %s (session revoked)", name, event.network_id)
            elif target:
                target.status = "online"
                target.last_heartbeat = datetime.now(timezone.utc)
                apply_presence_detail(target, payload, self.workspaces.resolve_busy_room)
                self.workspaces.save_agent_presence(target)
                self.work.write()
                return self._finish_event(event, rollback_revoked, presence_saved=True)
            return self._finish_event(event, rollback_revoked)

    def remove_agent(self, event: AgentLifecycleEvent, *, rollback_revoked: bool = False) -> AgentLifecycleEvent:
        with self._transaction():
            name = (event.payload or {}).get("agent_name")
            member = self.workspaces.find_agent(name) if name else None
            if member:
                self._remove_member(event, name, member)
            elif not name:
                logger.warning("agent.remove missing agent_name in payload")
            return self._finish_event(event, rollback_revoked)

    def release_hosted_agent(self, agent: str) -> None:
        with self._transaction():
            if self.workspaces.release_hosted_agent(agent) is None:
                return
            self.work.write()
            self.work.commit()

    def _remove_member(self, event, name, member):
        if member.agent_type == "cloud:openagents":
            raise AgentLifecycleRejected("built_in_agent", BUILT_IN_REMOVAL)
        member.status = "removed"
        self.workspaces.save_agent(member)
        self.work.write()

        if hosted_id := self.workspaces.release_hosted_agent(name):
            event.metadata["hosted_agent_id"] = hosted_id
        candidates = self.workspaces.master_candidates() if member.role == "master" else []
        if len(candidates) > 1:
            raise AmbiguousMasterSuccessor(event.network_id)
        successor = candidates[0] if candidates else None
        if successor is not None:
            successor.role = "master"
            self.workspaces.save_agent(successor)

        self.rooms.reassign_master(name, successor.agent_name if successor else None)
        event.metadata["removed_agent"] = name
        if successor:
            event.metadata["new_master"] = successor.agent_name
