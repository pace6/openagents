"""The Room module's persistence and access ports."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, TypedDict

from app.business.shared_facts import Room, Rooms as RoomReads


class RoomLifecycleKind(StrEnum):
    CREATE = "network.channel.create"
    ADD = "network.channel.join"
    REMOVE = "network.channel.leave"
    TRANSFER = "network.channel.transfer"


class RoomTransferStatus(StrEnum):
    UNCHANGED = "unchanged"
    STAGED = "staged"
    AUDITED = "audited"


RAW_ROOM_LIFECYCLE_EVENTS = frozenset(RoomLifecycleKind)


class RoomCreation(TypedDict, total=False):
    name: str
    title: str
    title_manually_set: bool
    master: str
    participants: list[str]
    human_participants: list[str]
    visibility: str
    owner_email: str
    creator_email: str
    sender_email: str
    director_email: str
    participants_can_invite: bool
    groups: list[str]
    resume_from: str


@dataclass(frozen=True)
class RoomLifecycleEvent:
    id: str
    network_id: str
    type: RoomLifecycleKind
    source: str
    target: str
    timestamp: int
    payload: dict | None
    metadata: dict
    visibility: str


@dataclass(frozen=True)
class RoomDraft:
    name: str
    title: str | None
    title_manually_set: bool
    created_by: str
    master_agent: str | None
    resume_from: str | None
    visibility: str
    owner_email: str | None
    participants_can_invite: bool
    director_email: str | None


class RoomRecord(Protocol):
    id: str
    name: str
    status: str
    visibility: str | None
    owner_email: str | None
    master_agent: str | None
    members_can_add_agents: bool


class RoomAgent(Protocol):
    agent_type: str | None
    owner_email: str | None


class RoomMembership(Protocol):
    channel_id: str
    agent_name: str


class RoomActor(Protocol):
    email: str | None
    owner_email: str | None

    @property
    def machine(self) -> bool: ...
    @property
    def is_agent(self) -> bool: ...
    @property
    def is_admin(self) -> bool: ...


class Rooms(RoomReads, Protocol):
    def builtin_assistant(self) -> bool: ...
    def create(self, draft: RoomDraft) -> RoomRecord: ...
    def retire(self, room: RoomRecord) -> None: ...
    def agent_names(self, room: str) -> list[str]: ...
    def agent_membership(self, room: str, agent: str) -> RoomMembership | None: ...
    def human_emails(self, room: str) -> set[str]: ...
    def add_person(self, room: str, email: str, *, flush: bool = False) -> None: ...
    def add_agent(self, room: str, name: str, *, flush: bool = False) -> None: ...
    def remove_agent(self, member: RoomMembership) -> None: ...
    def save_master(self, room: str, master: str | None) -> None: ...
    def save_owner(self, room: str, email: str, *, add_to_roster: bool) -> None: ...
    def reassign_master(self, removed: str, successor: str | None) -> None: ...
    def append_lifecycle_event(self, event: RoomLifecycleEvent) -> RoomLifecycleEvent: ...


class Grants(Protocol):
    def available_groups(self, ids: list[str]) -> set[str]: ...
    def grant_room(self, room: str, group_id: str, granted_by: str) -> None: ...


class WorkspaceCollaborators(Protocol):
    def ensure_collaborator(self, email: str, source: str) -> None: ...


class RoomAccess(Protocol):
    def workspace_member(self, email: str) -> bool: ...
    def identify(self, source: str, token: str | None, bearer: str | None) -> RoomActor: ...
    def agent(self, name: str) -> RoomAgent | None: ...
    def can_view_room(self, actor: RoomActor, room: Room) -> bool: ...
    def can_use_agent(self, actor: RoomActor, agent: RoomAgent) -> bool: ...


class RoomLifecyclePort(Protocol):
    def create_room(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent: ...
    def stage_create_room(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent: ...
    def add_member(self, change: RoomLifecycleEvent, token: str | None, bearer: str | None) -> RoomLifecycleEvent: ...
    def remove_member(self, change: RoomLifecycleEvent, token: str | None, bearer: str | None) -> RoomLifecycleEvent: ...
    def record_transfer(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent: ...
    def stage_transfer_room(self, room_id: str, previous_owner: str | None, new_owner: str,
                            audit: RoomLifecycleEvent | None) -> RoomTransferStatus: ...
