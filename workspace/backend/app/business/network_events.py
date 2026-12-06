"""Workspace event reads and commands sent to agent runtimes."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar, Protocol
from uuid import uuid4

from app.business.conversations import Poll, UnitOfWork


CONTROL_EVENT = "workspace.agent.control"
logger = logging.getLogger(__name__)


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


class AgentCommands(Protocol):
    def append(self, command: AgentCommand) -> AgentCommand: ...

    def feed_effect(self, saved: AgentCommand) -> Callable[[], None]: ...


class StopHistory(Protocol):
    def latest_human_post_at(self, room: str) -> int | None: ...

    def commands_after(self, timestamp: int, limit: int) -> list[dict | None]: ...


class WorkspaceEventPort(Protocol):
    def poll_network_events(self, query: Poll) -> NetworkEventPage: ...

    def submit_agent_command(self, command: AgentCommand) -> AgentCommand: ...

    def stage_agent_command(self, workspace: str, agent: str, action: str, payload: dict) -> None: ...


class RoomAgentWorkPort(Protocol):
    def stop_agent_work(self, command: AgentCommand) -> AgentCommand: ...

    def agent_work_stopped(self, room: str) -> bool: ...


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
    def __init__(self, work: UnitOfWork, events: NetworkEvents, commands: AgentCommands):
        self.work = work
        self.events = events
        self.commands = commands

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

    def stage_agent_command(self, workspace: str, agent: str, action: str, payload: dict) -> None:
        """Stage a command in the model, skill or relocation operation's transaction."""
        saved = self.commands.append(AgentCommand(
            str(uuid4()), workspace, "human:system", f"openagents:{agent}", 0,
            {"action": action, **(payload or {})}, {}, "direct",
        ))
        self.work.after_commit(self.commands.feed_effect(saved))


class RoomAgentWork:
    def __init__(self, work: UnitOfWork, commands: AgentCommands, history: StopHistory):
        self.work = work
        self.commands = commands
        self.history = history

    def stop_agent_work(self, command: AgentCommand) -> AgentCommand:
        return _commit_command(self.work, self.commands, command)

    def agent_work_stopped(self, room: str) -> bool:
        try:
            last_human = self.history.latest_human_post_at(room) or 0
            for payload in self.history.commands_after(last_human, 50):
                payload = payload or {}
                if payload.get("action") == "stop":
                    channel = payload.get("channel")
                    if not channel or channel == room:
                        return True
            return False
        except Exception:
            logger.warning("Stop-state lookup failed", exc_info=True)
            return False
