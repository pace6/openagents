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
    # [DRIVEN-PORT]: Rooms.room(name, *, lock)
    def room(self, name: str, *, lock: bool = False) -> Room | None:
        """Concept: a room and its members.
        Contract: returns the room of that name in the Workspace, whatever its status, with its agent
        members and whether it is a personal assistant room; None when there is none. Which statuses an
        operation accepts is the operation's rule. With lock it holds the room (key share) until the unit
        of work ends and reads it fresh.
        Not guaranteed: that the room's members or visibility stay as read without lock.
        """


class Agents(Protocol):
    # [DRIVEN-PORT]: Agents.agent(name, *, lock)
    def agent(self, name: str, *, lock: bool = False) -> Agent | None:
        """Concept: an agent (a Bot) in the Workspace.
        Contract: returns the agent of that name, whatever its status, with its owner, type, purpose,
        capabilities, whether a guest brought it and whether it is the built-in assistant; None when there
        is none. Which statuses an operation accepts is the operation's rule. With lock it holds the agent
        until the unit of work ends.
        Not guaranteed: that the agent's status or owner stays as read without lock.
        """

    # [DRIVEN-PORT]: Agents.builtin_assistant()
    def builtin_assistant(self) -> bool:
        """Concept: an agent (a Bot) in the Workspace.
        Contract: answers whether the Workspace has the built-in assistant. No lock.
        """


class Messages(Protocol):
    # [DRIVEN-PORT]: Messages.get(message_id, *, lock)
    def get(self, message_id: str, *, lock: bool = False) -> Message | None:
        """Concept: a message in a room or a DM.
        Contract: returns one event of any type in the Workspace, whoever may see it, or None; whether the
        reader may see it is the operation's check. With lock it holds the message for change until the
        unit of work ends, reads it fresh and keeps it for a later change in this unit of work.
        """

    # [DRIVEN-PORT]: Messages.claim_key(source, key)
    def claim_key(self, source: str, key: str) -> None:
        """Concept: a message in a room or a DM.
        Contract: holds the sender's delivery key in the Workspace until the unit of work ends, so two first
        posts with the same key save once.
        """


class Access(Protocol):
    # [DRIVEN-PORT]: Access.can_view_room(viewer, room)
    def can_view_room(self, viewer: Principal, room: Room) -> bool:
        """Concept: who may read a room and use an agent.
        Contract: applies the room-read rule for the viewer: owner, public room, member, grant, an agent
        inheriting its owner, machine.
        Not guaranteed: that the answer agrees with hidden_rooms, or stays true after it is read.
        """

    # [DRIVEN-PORT]: Access.hidden_rooms(viewer)
    def hidden_rooms(self, viewer: Principal) -> frozenset[str]:
        """Concept: who may read a room and use an agent.
        Contract: returns the names of the rooms the viewer may not read, from a short-lived cache.
        Not guaranteed: that the answer agrees with can_view_room for every room.
        """

    # [DRIVEN-PORT]: Access.can_use_agent(viewer, agent, *, room_sharing)
    def can_use_agent(self, viewer: Principal, agent: Agent, *, room_sharing: bool = True) -> bool:
        """Concept: who may read a room and use an agent.
        Contract: applies the agent-use rule; without room_sharing it leaves out sharing enabled in a room.
        Not guaranteed: that the answer stays true after it is read.
        """
