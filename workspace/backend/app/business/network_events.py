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
    # [DRIVEN-PORT]: NetworkEvents.page(query)
    def page(self, query: Poll) -> NetworkEventPage:
        """Concept: the events exchanged over the agent network.
        Contract: returns events the caller may read, filtered by the requested scope, event kind or kind
        prefix, and text. Events follow the requested (time, id) order and can be paged using before or
        after cursors. A page can contain both commands and other events. No lock.
        Not guaranteed: that a reader is told of a new event; a reader pages for it.
        """

    # [DRIVEN-PORT]: NetworkEvents.append(event, *, room_activity)
    def append(self, event: NetworkEvent, *, room_activity: str | None = None) -> NetworkEvent:
        """Concept: the events exchanged over the agent network.
        Contract: stages and flushes an accepted open-ended event with its kind, sender, destination,
        visibility, payload and metadata, stamped with the later of its own time and the current time, and
        returns it. When the operation names a room whose activity the event represents, it stages that
        room's activity time in the same unit of work.
        """


class Presence(Protocol):
    # [DRIVEN-PORT]: Presence.append(event)
    def append(self, event: PersonPresence) -> PersonPresence:
        """Concept: a browser connection joining, reporting presence or leaving.
        Contract: stages and flushes the presence event with its sender, destination, payload, visibility
        and metadata, in the unit of work. It returns the saved event with its id and time for the presence
        poll.
        Not guaranteed: a browser reporting when it leaves, or a live subscriber receiving the event.
        """


class AgentCommands(Protocol):
    # [DRIVEN-PORT]: AgentCommands.append(command)
    def append(self, command: AgentCommand) -> AgentCommand:
        """Concept: a command a runtime reads from the network.
        Contract: stages and flushes the addressed command in the caller's unit of work, marks a write, and
        returns the saved command with its id and time. A committed command can be read through
        `NetworkEvents.page`.
        Not guaranteed: that the agent reads the command.
        """


class StopHistory(Protocol):
    # [DRIVEN-PORT]: StopHistory.latest_human_post_at(room)
    def latest_human_post_at(self, room: str) -> int | None:
        """Concept: human posts and commands used to determine whether agent work in a room was stopped.
        Contract: returns the time of the room's most recent human post, or None if there is none.
        """

    # [DRIVEN-PORT]: StopHistory.commands_after(timestamp, limit)
    def commands_after(self, timestamp: int, limit: int) -> list[dict | None]:
        """Concept: human posts and commands used to determine whether agent work in a room was stopped.
        Contract: returns Workspace command payloads strictly newer than the given time, newest first, up
        to the requested limit.
        """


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
    # [DRIVING-PORT]: WorkspaceEventPort.poll_network_events(query)
    def poll_network_events(self, query: Poll) -> NetworkEventPage:
        """Use case: W8.1.
        Concept: the commands addressed to an agent and the other Workspace events it may see.
        Contract: in one unit of work, returns the page of events that match the query, with `has_more` and
        the ids of its oldest and newest returned items. It refuses a room hidden from the caller
        (RoomHidden).
        """

    # [DRIVING-PORT]: WorkspaceEventPort.submit_agent_command(command)
    def submit_agent_command(self, command: AgentCommand) -> AgentCommand:
        """Use case: W11.1.
        Concept: an open-ended command a participant sends to an agent.
        Contract: in one unit of work, saves the command and commits; returns the saved command with its id
        and time. A command whose metadata marks a revoked session rolls back and raises
        CommandSessionRevoked.
        Not guaranteed: that the agent reads the command.
        """

    # [DRIVING-PORT]: WorkspaceEventPort.record_network_event(actor, envelope)
    def record_network_event(self, actor: str, envelope: OpaqueEventEnvelope) -> NetworkEvent:
        """Use case: W10.1.
        Concept: an open-ended event a service records in the Workspace.
        Contract: in one unit of work, saves the event under the actor as received (destination,
        visibility, payload and metadata), with its room's activity time when its kind begins with
        `workspace.message` and its destination is a room, and commits; returns the saved event. A storage
        or commit failure rolls back. It refuses a posted message
        (MessagePostingRequired), which must use the posting operations, and rolls back with
        CommandSessionRevoked when the metadata marks a revoked session.
        """

    # [DRIVING-PORT]: WorkspaceEventPort.record_person_presence(presence)
    def record_person_presence(self, presence: PersonPresence) -> PersonPresence:
        """Use case: W9.1.
        Concept: a browser connection that joined, is still present or left.
        Contract: in one unit of work, saves the presence event and commits; returns the saved event. It
        updates no agent membership. It rolls back with CommandSessionRevoked when the metadata marks a
        revoked session.
        """


class RoomAgentWorkPort(Protocol):
    # [DRIVING-PORT]: RoomAgentWorkPort.stop_agent_work(command)
    def stop_agent_work(self, command: AgentCommand) -> AgentCommand:
        """Use case: R5.5.
        Concept: a person stopping work by an agent in a room or across the Workspace.
        Contract: in one unit of work, saves the stop command and commits; returns the saved command. A
        command whose metadata marks a revoked session rolls back and raises CommandSessionRevoked.
        Not guaranteed: that the agent reads the command.
        """

    # [DRIVING-PORT]: RoomAgentWorkPort.is_room_stopped(room)
    def is_room_stopped(self, room: str) -> bool:
        """Use case: R5.5.
        Concept: whether agent work in a room was stopped.
        Contract: answers whether a stop command for the room, or for the whole Workspace, was sent after
        the room's most recent human post, among the newest fifty commands since then. It answers no when
        the lookup fails, which is logged. It opens no unit of work.
        """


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
