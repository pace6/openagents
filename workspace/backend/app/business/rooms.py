"""The Room module's persistence and access ports."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, TypedDict

from app.business.access import Principal
from app.business.shared_facts import Rooms as RoomReads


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


@dataclass(frozen=True)
class RoomSettingsTarget:
    """The room a settings change names, with the Workspace facts that decide whether its transfer is audited."""
    workspace: str
    name: str
    workspace_token: bool
    require_login: bool


@dataclass(frozen=True)
class RoomSettingsCaller:
    """Who changes a room's settings.

    `admin` is the caller's Workspace role (admin or owner, or a machine credential); `actor_name` is how a
    notice names the caller.
    """
    viewer: Principal
    admin: bool
    actor_name: str


@dataclass(frozen=True)
class RoomSettingsChanges:
    """The settings a request asks to change; None leaves a setting as it is. `icon_given` says the request
    named an icon, so a None icon there clears it."""
    icon_given: bool = False
    icon: str | None = None
    visibility: str | None = None
    participants_can_invite: bool | None = None
    members_can_add_agents: bool | None = None
    owner_email: str | None = None


class RoomSettingsRefused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class PersonalRoomNotShareable(RoomSettingsRefused):
    """A personal Yumi room is never shared."""


class RoomIcons(Protocol):
    def uploaded_here(self, icon: str) -> bool: ...


class Rooms(RoomReads, Protocol):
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
    def save_settings(self, room: str, settings: Mapping[str, str | bool | None]) -> None: ...
    def reassign_master(self, removed: str, successor: str | None) -> None: ...
    def append_lifecycle_event(self, event: RoomLifecycleEvent) -> RoomLifecycleEvent: ...


class Grants(Protocol):
    def available_groups(self, ids: list[str]) -> set[str]: ...
    def grant_room(self, room: str, group_id: str, granted_by: str) -> None: ...


class WorkspaceCollaborators(Protocol):
    def ensure_collaborator(self, email: str, source: str) -> None: ...


class RoomAccess(Protocol):
    def workspace_member(self, email: str) -> bool: ...
    def identify(self, source: str, token: str | None, bearer: str | None) -> Principal: ...


class RoomLifecyclePort(Protocol):
    def check_room_create(self, person: Principal, request: RoomCreation) -> RoomCreation: ...
    def create_room(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent: ...
    def stage_create_room(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent: ...
    def add_member(self, change: RoomLifecycleEvent, token: str | None, bearer: str | None) -> RoomLifecycleEvent: ...
    def remove_member(self, change: RoomLifecycleEvent, token: str | None, bearer: str | None) -> RoomLifecycleEvent: ...
    def record_transfer(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent: ...
    def update_room_settings(self, caller: RoomSettingsCaller, room: RoomSettingsTarget,
                             changes: RoomSettingsChanges) -> dict: ...
