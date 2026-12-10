"""The Room module's persistence and access ports."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, TypedDict

from app.business.access import Principal
from app.business.shared_facts import Rooms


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
    # [DRIVEN-PORT]: RoomIcons.uploaded_here(icon)
    def uploaded_here(self, icon: str) -> bool:
        """Concept: a picture a room's icon names.
        Contract: answers whether the icon is the address of a picture uploaded to this Workspace. No lock.
        Not guaranteed: that the picture stays stored after the read.
        """


class RoomStore(Rooms, Protocol):
    # [DRIVEN-PORT]: RoomStore.create(draft)
    def create(self, draft: RoomDraft) -> RoomRecord:
        """Concept: a room and its members.
        Contract: stages an active room from the draft, flushes, and returns it for the rest of the unit of
        work. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomStore.retire(room)
    def retire(self, room: RoomRecord) -> None:
        """Concept: a room and its members.
        Contract: stages the room as deleted, without flushing. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomStore.agent_names(room)
    def agent_names(self, room: str) -> list[str]:
        """Concept: a room and its members.
        Contract: returns the names of the room's agent members, ordered by name. No lock.
        """

    # [DRIVEN-PORT]: RoomStore.agent_membership(room, agent)
    def agent_membership(self, room: str, agent: str) -> RoomMembership | None:
        """Concept: a room and its members.
        Contract: returns the agent's membership of the room, or None. No lock.
        """

    # [DRIVEN-PORT]: RoomStore.human_emails(room)
    def human_emails(self, room: str) -> set[str]:
        """Concept: a room and its members.
        Contract: returns the email addresses of the room's person members. No lock.
        """

    # [DRIVEN-PORT]: RoomStore.add_person(room, email, *, flush)
    def add_person(self, room: str, email: str, *, flush: bool = False) -> None:
        """Concept: a room and its members.
        Contract: stages the person's membership of the room, flushing when asked. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomStore.add_agent(room, name, *, flush)
    def add_agent(self, room: str, name: str, *, flush: bool = False) -> None:
        """Concept: a room and its members.
        Contract: stages the agent's membership of the room, flushing when asked. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomStore.remove_agent(member)
    def remove_agent(self, member: RoomMembership) -> None:
        """Concept: a room and its members.
        Contract: stages the membership's deletion and flushes. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomStore.save_master(room, master)
    def save_master(self, room: str, master: str | None) -> None:
        """Concept: a room and its members.
        Contract: stages the room's master agent, or none, and flushes. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomStore.save_owner(room, email, *, add_to_roster)
    def save_owner(self, room: str, email: str, *, add_to_roster: bool) -> None:
        """Concept: a room and its members.
        Contract: stages the room's new owner, and the owner's room membership when add_to_roster, and
        flushes. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomStore.save_settings(room, settings)
    def save_settings(self, room: str, settings: Mapping[str, str | bool | None]) -> None:
        """Concept: a room and its members.
        Contract: stages the settings named among icon, visibility and the two participant switches,
        without flushing; it ignores any other name. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomStore.reassign_master(removed, successor)
    def reassign_master(self, removed: str, successor: str | None) -> None:
        """Concept: a room and its members.
        Contract: stages, in every room of the Workspace whose master is the removed agent, the successor
        or no master, and flushes. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomStore.append_lifecycle_event(event)
    def append_lifecycle_event(self, event: RoomLifecycleEvent) -> RoomLifecycleEvent:
        """Concept: a room and its members.
        Contract: stages the lifecycle event with its assigned timestamp and visibility, flushing the room
        first for a creation, and returns the saved event. The caller owns commit.
        Not guaranteed: that a live subscriber sees the change.
        """


class Grants(Protocol):
    # [DRIVEN-PORT]: Grants.available_groups(ids)
    def available_groups(self, ids: list[str]) -> set[str]:
        """Concept: a grant to a person, an agent or a group.
        Contract: returns the requested groups that belong to the Workspace. No lock.
        """

    # [DRIVEN-PORT]: Grants.grant_room(room, group_id, granted_by)
    def grant_room(self, room: str, group_id: str, granted_by: str) -> None:
        """Concept: a grant to a person, an agent or a group.
        Contract: stages read and act rights for the group on the room, leaving an identical active grant
        in place. The caller owns commit.
        Not guaranteed: that checks already running see the grant.
        """


class WorkspaceCollaborators(Protocol):
    # [DRIVEN-PORT]: WorkspaceCollaborators.ensure_collaborator(email, source)
    def ensure_collaborator(self, email: str, source: str) -> None:
        """Concept: a person's collaborator record in the Workspace.
        Contract: stages an editor collaborator added by the source when the person is not one yet; an
        existing collaborator keeps their role. The caller owns commit.
        """


class RoomAccess(Protocol):
    # [DRIVEN-PORT]: RoomAccess.workspace_member(email)
    def workspace_member(self, email: str) -> bool:
        """Concept: a participant and Workspace membership.
        Contract: answers whether the email belongs to a Workspace member. No lock.
        """

    # [DRIVEN-PORT]: RoomAccess.identify(source, token, bearer)
    def identify(self, source: str, token: str | None, bearer: str | None) -> Principal:
        """Concept: a participant and Workspace membership.
        Contract: resolves the participant from the event source and credential; a bearer can update the
        caller's user record in the unit of work.
        Not guaranteed: that the participant may change the room's membership; Business Logic applies its
        own rules.
        """


class RoomLifecyclePort(Protocol):
    # [DRIVING-PORT]: RoomLifecyclePort.check_room_create(person, request)
    def check_room_create(self, person: Principal, request: RoomCreation) -> RoomCreation:
        """Use case: R1.1.
        Concept: a signed person's raw room-creation request.
        Contract: returns the request with the person as creator and owner. It refuses (RoomLifecycleRejected,
        "You do not have direct access to this agent") when a named participant or master is missing,
        removed, or not an agent the person may start directly. It reads only. Boundary
        (app/boundary/room_lifecycle.py) calls it.
        """

    # [DRIVING-PORT]: RoomLifecyclePort.create_room(change)
    def create_room(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent:
        """Use case: R1.1.
        Concept: a room opened for a topic, with its members.
        Contract: in one unit of work, stages the room as stage_create_room does and commits; returns the
        saved creation event. When the event names no visibility, the room is private if the event's
        source is a person (`human:`) and it names a creator email, and public otherwise. It refuses a revoked bot session. Any error rolls back. Boundary
        (app/boundary/room_lifecycle.py) calls it.
        """

    # [DRIVING-PORT]: RoomLifecyclePort.stage_create_room(change)
    def stage_create_room(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent:
        """Use case: R1.1.
        Concept: a room opened for a topic, staged in another operation's unit of work.
        Contract: stages the room, its owner, creator and named people and agents as members, collaborator
        records for named people, and read and act grants for the named groups of the Workspace; then
        stages the creation event and returns it. The room is private when a person creates it with an
        email and names no visibility, public otherwise. It refuses (RoomLifecycleRejected) a reserved
        assistant name, the built-in assistant as a member, and resuming a personal room or a private room
        that the named people were not all in. The caller owns commit. Infrastructure (the issue-discussion
        and room-kickoff adapters under app/infrastructure/postgres) calls it.
        """

    # [DRIVING-PORT]: RoomLifecyclePort.add_member(change, token, bearer)
    def add_member(self, change: RoomLifecycleEvent, token: str | None, bearer: str | None) -> RoomLifecycleEvent:
        """Use case: R2.1.
        Concept: an agent added to a room, including one joining as itself.
        Contract: in one unit of work, adds the agent when it is not a member yet, making it master of a
        room with none, records the event and commits; a repeat or an event that names no room or agent
        still records the event. It refuses (RoomLifecycleRejected) a routine room, a missing room, a
        personal room or the built-in assistant, a caller who may not add agents to the room, and a revoked
        bot session. Any error rolls back. Boundary (app/boundary/room_lifecycle.py) calls it.
        """

    # [DRIVING-PORT]: RoomLifecyclePort.remove_member(change, token, bearer)
    def remove_member(self, change: RoomLifecycleEvent, token: str | None, bearer: str | None) -> RoomLifecycleEvent:
        """Use case: R2.2.
        Concept: an agent removed from a room, including one leaving as itself.
        Contract: in one unit of work, removes the agent's membership when there is one; when it was the
        master, the first remaining agent by name becomes master, or none. It records the event and
        commits; an event that changes no membership still records it. It refuses (RoomLifecycleRejected) a
        routine room, a missing or personal room, a caller who is not the room's owner, an admin in the
        room or the agent's owner, and a revoked bot session. Any error rolls back. Boundary
        (app/boundary/room_lifecycle.py) calls it.
        """

    # [DRIVING-PORT]: RoomLifecyclePort.record_transfer(change)
    def record_transfer(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent:
        """Use case: R2.5.
        Concept: a submitted room transfer event.
        Contract: in one unit of work, records the event and commits, without changing the owner. It
        refuses a revoked bot session. Boundary (app/boundary/room_lifecycle.py) calls it.
        """

    # [DRIVING-PORT]: RoomLifecyclePort.update_room_settings(caller, room, changes)
    def update_room_settings(self, caller: RoomSettingsCaller, room: RoomSettingsTarget,
                             changes: RoomSettingsChanges) -> dict:
        """Use case: R2.5.
        Concept: a room owner or admin changing a room's icon, visibility, participant switches or owner.
        Contract: in one unit of work, applies the requested changes and commits; returns what changed.
        Making a room private keeps the caller and the owner in it. A transfer adds the new owner to the
        room, is audited when the Workspace has a token or does not require sign-in, and notifies the new
        owner unless they made the change; an audited transfer commits before its notification is staged,
        so a failing notification leaves the transfer saved, and a transfer whose audit is refused commits
        together with its notification. It refuses a missing, deleted or hidden room
        (404), a personal room's sharing settings (403), an icon change by anyone but the owner (403), a
        visibility or switch change by anyone but the owner or an admin in the room (403), a transfer by
        anyone but the owner or an admin (403), and an invalid icon, visibility or new owner (400). A
        refusal saves nothing. Boundary (app/boundary/room_lifecycle.py) calls it.
        Not guaranteed: the audit event of a transfer; when it fails, the transfer is saved without it.
        """
