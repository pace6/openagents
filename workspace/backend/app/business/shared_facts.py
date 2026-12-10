"""Workspace facts shared by Business Logic operations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from app.business.access import Principal
    from app.business.conversations import Message


@dataclass(frozen=True)
class Room:
    name: str
    id: str
    title: str | None
    title_manually_set: bool | None
    status: str | None
    visibility: str | None
    personal: bool
    owner_email: str | None
    master_agent: str | None
    director_email: str | None
    members_can_add_agents: bool
    service_id: str | None
    response_mode: str
    orchestration_mode: str
    orchestration_instruction: str | None
    agents: tuple[str, ...]
    created_at: datetime | None
    last_event_at: int | None
    participants_can_invite: bool | None = None


@dataclass(frozen=True)
class Agent:
    agent_name: str
    display_name: str | None
    agent_type: str | None
    status: str | None
    owner_email: str | None
    purpose: str | None
    guest: bool
    builtin_assistant: bool
    capabilities: tuple[str, ...]


class RequestAgent(Protocol):
    agent_name: str
    status: str
    owner_email: str | None


class Rooms(Protocol):
    def room(self, name: str, *, lock: bool = False) -> Room | None:
        """Read any status in the Workspace. With lock, refresh and hold the room until the unit of work ends."""
        ...


class Agents(Protocol):
    def agent(self, name: str, *, lock: bool = False) -> Agent | None:
        """Read any status in the Workspace. With lock, hold the agent for update to end of work."""
        ...

    def builtin_assistant(self) -> bool:
        """Report whether the Workspace has the built-in assistant."""
        ...


class Messages(Protocol):
    def get(self, message_id: str, *, lock: bool = False) -> Message | None:
        """Read any physical event type in the Workspace, without a viewer filter."""
        ...

    def claim_key(self, source: str, key: str) -> None:
        """Hold the sender's delivery key in the Workspace until the unit of work ends."""
        ...


class Access(Protocol):
    def can_view_room(self, viewer: Principal, room: Room) -> bool:
        """Apply the point room-read rule for this viewer."""
        ...

    def hidden_rooms(self, viewer: Principal) -> frozenset[str]:
        """Read the viewer's hidden room names from the short-lived permission cache."""
        ...

    def can_use_agent(self, viewer: Principal, agent: Agent, *, room_sharing: bool = True) -> bool:
        """Apply the agent-use rule, including room sharing only when requested."""
        ...
