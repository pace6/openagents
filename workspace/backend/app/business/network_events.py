"""Read and record Workspace events and commands sent to agent runtimes."""

from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar, Protocol

from app.business.conversations import Poll, UnitOfWork


CONTROL_EVENT = "workspace.agent.control"


@dataclass(frozen=True)
class NetworkEvent:
    id: str
    network_id: str
    type: str
    source: str
    target: str
    timestamp: int
    payload: dict | None
    metadata: dict | None
    visibility: str | None


@dataclass(frozen=True)
class OpaqueEventEnvelope:
    id: str
    network_id: str
    type: str
    target: str
    timestamp: int
    payload: dict | None
    metadata: dict
    visibility: str


class PersonPresenceKind(StrEnum):
    JOINED = "workspace.user.joined"
    HEARTBEAT = "workspace.user.heartbeat"
    LEFT = "workspace.user.left"


@dataclass(frozen=True)
class PersonPresence(NetworkEvent):
    type: PersonPresenceKind


@dataclass(frozen=True)
class NetworkEventPage:
    rows: list[NetworkEvent]
    after_position: dict | None
    head_snapshot: dict | None
    empty_membership: bool
    invalid_conversation: bool
    scanned_cursor: str | None
    scanned_more: bool | None


@dataclass(frozen=True)
class AgentCommand:
    type: ClassVar[str] = CONTROL_EVENT

    id: str
    network_id: str
    source: str
    target: str
    timestamp: int
    payload: dict | None
    metadata: dict
    visibility: str


class CommandSessionRevoked(Exception):
    """The legacy raw event metadata requests a session-revoked response."""


class NetworkEvents(Protocol):
    def page(self, query: Poll) -> NetworkEventPage: ...

    def append(self, event: NetworkEvent, *, room_activity: str | None = None) -> NetworkEvent: ...


class Presence(Protocol):
    def append(self, event: PersonPresence) -> PersonPresence: ...


class AgentCommands(Protocol):
    def append(self, command: AgentCommand) -> AgentCommand: ...


class StopHistory(Protocol):
    def latest_human_post_at(self, room: str) -> int | None: ...

    def commands_after(self, timestamp: int, limit: int) -> list[dict | None]: ...


class WorkspaceEventPort(Protocol):
    def poll_network_events(self, query: Poll) -> NetworkEventPage: ...

    def submit_agent_command(self, command: AgentCommand) -> AgentCommand: ...

    def record_network_event(self, actor: str, envelope: OpaqueEventEnvelope) -> NetworkEvent: ...

    def record_person_presence(self, presence: PersonPresence) -> PersonPresence: ...


class RoomAgentWorkPort(Protocol):
    def stop_agent_work(self, command: AgentCommand) -> AgentCommand: ...


def _commit_command(work: UnitOfWork, commands: AgentCommands, command: AgentCommand) -> AgentCommand:
    work.open()
    try:
        saved = commands.append(command)
        if saved.metadata.get("session_error") == "session_revoked":
            raise CommandSessionRevoked()
        work.commit()
    except Exception:
        work.rollback()
        raise
    return saved


class WorkspaceEvents:
    def __init__(self, work: UnitOfWork, events: NetworkEvents, commands: AgentCommands, presence: Presence):
        self.work = work
        self.events = events
        self.commands = commands
        self.presence = presence

    def poll_network_events(self, query: Poll) -> NetworkEventPage:
        self.work.open()
        try:
            page = self.events.page(query)
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        return page

    def submit_agent_command(self, command: AgentCommand) -> AgentCommand:
        return _commit_command(self.work, self.commands, command)

    def record_network_event(self, actor: str, envelope: OpaqueEventEnvelope) -> NetworkEvent:
        event = NetworkEvent(envelope.id, envelope.network_id, envelope.type, actor, envelope.target,
                             envelope.timestamp, envelope.payload, envelope.metadata, envelope.visibility)
        room = None
        if event.type.startswith("workspace.message") and event.target.startswith("channel/"):
            room = event.target.removeprefix("channel/")
        return self._record(event, lambda item: self.events.append(item, room_activity=room))

    def record_person_presence(self, presence: PersonPresence) -> PersonPresence:
        return self._record(presence, self.presence.append)

    def _record(self, event, append):
        self.work.open()
        try:
            saved = append(event)
            self.work.write()
            if (saved.metadata or {}).get("session_error") == "session_revoked":
                raise CommandSessionRevoked()
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        return saved


class RoomAgentWork:
    def __init__(self, work: UnitOfWork, commands: AgentCommands):
        self.work = work
        self.commands = commands

    def stop_agent_work(self, command: AgentCommand) -> AgentCommand:
        return _commit_command(self.work, self.commands, command)
