"""Workspace membership and presence operations for agent runtimes."""

import logging
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from app.business.agent_names import ALLOWED_ROLES, agent_name_problem
from app.business.conversations import UnitOfWork
from app.business.direct_messages import SESSION_REVOKED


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
class HostedRuntimeRemoval:
    agent: str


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


class Workspaces(Protocol):
    def lock_agent_namespace(self) -> None: ...

    def find_agent(self, name: str) -> AgentMembership | None: ...

    def name_in_use_by(self, name: str) -> str | None: ...

    def connection_for(self, token: str | None) -> AgentConnection | None: ...

    def uses_shared_credential(self, token: str | None) -> bool: ...

    def find_legacy_connection(self, connection_id: str) -> AgentConnection | None: ...

    def allows_unowned_connection(self) -> bool: ...

    def legacy_owner(self) -> str | None: ...

    def record_activity(self, at: datetime) -> None: ...

    def save_agent(self, agent: AgentMembership | ConnectedAgent) -> None: ...

    def save_agent_presence(self, agent: AgentMembership) -> None: ...

    def check_session(self, name: str, session: str | None) -> str | None: ...

    def resolve_busy_room(self, name: str, agent: str) -> str | None: ...

    def release_hosted_runtime(self, agent: str) -> str | None: ...

    def find_master_successor(self) -> AgentMembership | None: ...

    def append_lifecycle_event(self, event: AgentLifecycleEvent) -> AgentLifecycleEvent: ...


class RoomMasters(Protocol):
    def reassign_master(self, removed: str, successor: str | None) -> None: ...


class AgentLifecyclePort(Protocol):
    def connect_agent(self, event: AgentLifecycleEvent, token: str | None, *, rollback_revoked: bool
                      ) -> AgentLifecycleEvent: ...

    def disconnect_agent(self, event: AgentLifecycleEvent, *, rollback_revoked: bool) -> AgentLifecycleEvent: ...

    def record_agent_presence(self, event: AgentLifecycleEvent, *, rollback_revoked: bool) -> AgentLifecycleEvent: ...

    def remove_agent(self, request: AgentLifecycleEvent | HostedRuntimeRemoval, *, rollback_revoked: bool = False
                     ) -> AgentLifecycleEvent | None: ...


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
    def __init__(self, work: UnitOfWork, workspaces: Workspaces, rooms: RoomMasters):
        self.work = work
        self.workspaces = workspaces
        self.rooms = rooms

    @contextmanager
    def _transaction(self):
        self.work.open()
        try:
            yield
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise

    def _finish_event(self, event: AgentLifecycleEvent, rollback_revoked: bool) -> AgentLifecycleEvent:
        if event.type != AgentLifecycleKind.PING:
            event = self.workspaces.append_lifecycle_event(event)
        if rollback_revoked and event.metadata.get("session_error") == "session_revoked":
            raise AgentLifecycleRejected("session_revoked", SESSION_REVOKED)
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

            self.workspaces.lock_agent_namespace()
            member = self.workspaces.find_agent(name)
            if member and member.status == "removed":
                raise AgentLifecycleRejected("agent_removed")

            now = datetime.now(timezone.utc)
            connection = self._join_connection(token, member, payload.get("node_id"))
            node_id = connection.id if connection else None
            if connection and not connection.owner_email and not self.workspaces.allows_unowned_connection():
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
                clash = self.workspaces.name_in_use_by(name)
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

            self.workspaces.record_activity(now)
            self.workspaces.save_agent(member)
            event.metadata.update(role=member.role, network_id=event.network_id, session_id=session)
            return self._finish_event(event, rollback_revoked)

    def _join_connection(self, token, member, claimed_node):
        connection = self.workspaces.connection_for(token)
        if connection is None and self.workspaces.uses_shared_credential(token):
            legacy_id = member.node_id if member and member.node_id else claimed_node
            if legacy_id:
                try:
                    legacy_id = str(UUID(str(legacy_id)))
                except (ValueError, TypeError, AttributeError) as exc:
                    raise AgentLifecycleRejected("invalid_connection") from exc
                connection = self.workspaces.find_legacy_connection(legacy_id)
        return connection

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
            return self._finish_event(event, rollback_revoked)

    def record_agent_presence(self, event: AgentLifecycleEvent, *, rollback_revoked: bool) -> AgentLifecycleEvent:
        with self._transaction():
            payload = event.payload or {}
            name = payload.get("agent_name")
            if name:
                revoked = self.workspaces.check_session(name, payload.get("session_id")) == "session_revoked"
                member = None if revoked else self.workspaces.find_agent(name)
                if revoked or (member and member.status == "removed"):
                    event.metadata["session_error"] = "session_revoked"
                    logger.info("Rejected heartbeat for %s in %s (session revoked)", name, event.network_id)
                elif member:
                    member.status = "online"
                    member.last_heartbeat = datetime.now(timezone.utc)
                    apply_presence_detail(member, payload, self.workspaces.resolve_busy_room)
                    self.workspaces.save_agent_presence(member)
            return self._finish_event(event, rollback_revoked)

    def remove_agent(self, request: AgentLifecycleEvent | HostedRuntimeRemoval, *, rollback_revoked: bool = False
                     ) -> AgentLifecycleEvent | None:
        with self._transaction():
            if isinstance(request, HostedRuntimeRemoval):
                self.workspaces.release_hosted_runtime(request.agent)
                return None
            name = (request.payload or {}).get("agent_name")
            member = self.workspaces.find_agent(name) if name else None
            if member:
                self._remove_member(request, name, member)
            elif not name:
                logger.warning("agent.remove missing agent_name in payload")
            return self._finish_event(request, rollback_revoked)

    def _remove_member(self, event, name, member):
        if member.agent_type == "cloud:openagents":
            raise AgentLifecycleRejected("built_in_agent", BUILT_IN_REMOVAL)
        member.status = "removed"
        self.workspaces.save_agent(member)

        if hosted_id := self.workspaces.release_hosted_runtime(name):
            event.metadata["hosted_agent_id"] = hosted_id
        successor = self.workspaces.find_master_successor() if member.role == "master" else None
        if successor:
            successor.role = "master"
            self.workspaces.save_agent(successor)

        self.rooms.reassign_master(name, successor.agent_name if successor else None)
        event.metadata["removed_agent"] = name
        if successor:
            event.metadata["new_master"] = successor.agent_name
