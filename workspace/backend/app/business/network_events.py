"""Read and record Workspace events and commands sent to agent runtimes."""

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar, Protocol

from app.business.conversations import Poll, UnitOfWork, finish_poll_page, require_visible_poll_room


logger = logging.getLogger(__name__)

CONTROL_EVENT = "workspace.agent.control"
MESSAGE_POSTED = "workspace.message.posted"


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
    has_more: bool = False
    oldest_id: str | None = None
    newest_id: str | None = None
    next_cursor: str | None = None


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


class MessagePostingRequired(Exception):
    """A chat post must use the posting operations."""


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


def agent_work_stopped(history: StopHistory, room: str) -> bool:
    """Keep a late agent reply from restarting work after a person presses Stop."""
    try:
        last_human = history.latest_human_post_at(room) or 0
        for payload in history.commands_after(last_human, 50):
            payload = payload or {}
            if payload.get("action") == "stop":
                channel = payload.get("channel")
                if not channel or channel == room:
                    return True
        return False
    except Exception:
        logger.warning("Stop-state lookup failed", exc_info=True)
        return False


class WorkspaceEventPort(Protocol):
    def poll_network_events(self, query: Poll) -> NetworkEventPage: ...

    def submit_agent_command(self, command: AgentCommand) -> AgentCommand: ...

    def record_network_event(self, actor: str, envelope: OpaqueEventEnvelope) -> NetworkEvent: ...

    def record_person_presence(self, presence: PersonPresence) -> PersonPresence: ...


class RoomAgentWorkPort(Protocol):
    def stop_agent_work(self, command: AgentCommand) -> AgentCommand: ...

    def is_room_stopped(self, room: str) -> bool: ...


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
        require_visible_poll_room(query)
        self.work.open()
        try:
            page = self.events.page(query)
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        return finish_poll_page(page, query)

    def submit_agent_command(self, command: AgentCommand) -> AgentCommand:
        return _commit_command(self.work, self.commands, command)

    def record_network_event(self, actor: str, envelope: OpaqueEventEnvelope) -> NetworkEvent:
        if envelope.type == MESSAGE_POSTED:
            raise MessagePostingRequired("Messages must use the posting operations")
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
    def __init__(self, work: UnitOfWork, commands: AgentCommands, history: StopHistory):
        self.work = work
        self.commands = commands
        self.history = history

    def stop_agent_work(self, command: AgentCommand) -> AgentCommand:
        return _commit_command(self.work, self.commands, command)

    def is_room_stopped(self, room: str) -> bool:
        return agent_work_stopped(self.history, room)
