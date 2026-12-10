"""Owner-controlled sharing settings, grants and targeted invitations."""

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import ClassVar, Literal, Protocol

from app.business.access import Principal
from app.business.approvals import ApprovalWorkspace
from app.business.conversations import UnitOfWork
from app.business.notifications import NotificationDraft, NotificationStaging
from app.business.room_names import PERSONAL_ONLY
from app.business.shared_facts import Access, Agents, RequestAgent, Room, Rooms
from app.business.sharing import (
    SharingDecisionRefused, SharingMode, SharingSetting, agent_owned_by,
)


logger = logging.getLogger("app.routers.sharing")


def normal_email(email: str | None) -> str | None:
    return (email or "").strip().lower() or None


def valid_email(email: str | None) -> bool:
    if not email:
        return False
    parts = email.split("@")
    return len(parts) == 2 and all(parts) and not any(char.isspace() for char in email)


@dataclass(frozen=True)
class DirectGrantView:
    id: str
    email: str
    display_name: str | None
    granted_by: str | None
    note: str | None
    rights: list[str]
    expires_at: datetime | None
    created_at: datetime | None


@dataclass(frozen=True)
class GrantedAgent:
    email: str
    already_granted: bool = False


@dataclass(frozen=True)
class TargetedInvite:
    id: str
    email: str
    role: str
    token: str


class GrantRecord(Protocol):
    id: str
    revoked_at: datetime | None


@dataclass(frozen=True)
class AgentGrantResource:
    kind: ClassVar[Literal["agent"]] = "agent"
    id: str
    owner: str | None
    display_name: str | None
    examples: Sequence[str]

    @property
    def title(self) -> str:
        return self.display_name or f"@{self.id}"


@dataclass(frozen=True)
class ServiceGrantResource:
    kind: ClassVar[Literal["service"]] = "service"
    id: str
    owner: str | None

    @property
    def title(self) -> str:
        return self.id


GrantResource = AgentGrantResource | ServiceGrantResource


@dataclass(frozen=True)
class RoomSharingView:
    enabled: bool
    mode: str


@dataclass(frozen=True)
class ResourceGrantInput:
    grantee_kind: str
    grantee_id: str
    rights: list[str] | None
    scope: object
    expires_at: str | None
    budget: float | None
    note: str | None


GRANT_RIGHTS = ("read", "act", "share")
GRANTEE_KINDS = ("human", "agent", "group")


def grant_expiry(raw: str | None) -> datetime | None:
    if raw is None or not raw.strip():
        return None
    stamp = raw.strip()
    if stamp.endswith("Z"):
        stamp = stamp[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError as exc:
        raise SharingRefused(400, "expires_at must be an ISO-8601 timestamp") from exc
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if when <= datetime.now(timezone.utc):
        raise SharingRefused(400, "expires_at must be in the future")
    return when


def grant_budget(raw: float | None) -> Decimal | None:
    if raw is None:
        return None
    try:
        budget = Decimal(str(raw))
    except InvalidOperation as exc:
        raise SharingRefused(400, "budget must be a number") from exc
    if budget < 0:
        raise SharingRefused(400, "budget must be >= 0")
    return budget


@dataclass(frozen=True)
class ResourceGrantDraft:
    resource_kind: str
    resource_id: str
    grantee_kind: str
    grantee_id: str
    rights: list[str]
    scope: object
    expires_at: datetime | None
    budget: Decimal | None
    granted_by: str
    note: str | None


@dataclass(frozen=True)
class AgentInvitation:
    email: str
    token: str
    url: str
    email_sent: bool


class SharingRefused(SharingDecisionRefused):
    def __init__(self, status, message, *, detail=False):
        super().__init__(status, message)
        self.detail = detail


class ManagedAgent(RequestAgent, Protocol):
    display_name: str | None
    purpose: str | None


class SharingMemberships(Protocol):
    # [DRIVEN-PORT]: SharingMemberships.can_manage_grant(workspace, resource)
    def can_manage_grant(self, workspace: str, resource: GrantResource) -> bool:
        """Concept: Workspace membership, room people and reviewer membership.
        Contract: takes the loaded agent or service kind, id and owner and reports whether the caller of the
        operation's scope may manage grants on it, through the existing Access evaluator until
        Sharing/Workspace push 2. No lock.
        """

    # [DRIVEN-PORT]: SharingMemberships.member(workspace, email)
    def member(self, workspace: ApprovalWorkspace, email: str) -> bool:
        """Concept: Workspace membership, room people and reviewer membership.
        Contract: reports whether the email belongs to a Workspace member, by a membership record or by the
        legacy creator or collaborator match, in the caller's transaction. No lock.
        """

    # [DRIVEN-PORT]: SharingMemberships.labels(emails)
    def labels(self, emails: Sequence[str]) -> dict[str, str | None]:
        """Concept: Workspace membership, room people and reviewer membership.
        Contract: returns the stored display name of each given email that has a user record; an email with
        no record is left out.
        """

    # [DRIVEN-PORT]: SharingMemberships.people(room)
    def people(self, room: Room) -> Collection[str]:
        """Concept: Workspace membership, room people and reviewer membership.
        Contract: returns the email addresses of the room's person members, in the caller's transaction.
        No lock.
        Not guaranteed: an owner setting granting a person access to rooms they cannot read.
        """

    # [DRIVEN-PORT]: SharingMemberships.set_room_sharing(room, owner, mode)
    def set_room_sharing(self, room: Room, owner: str, mode: SharingMode) -> SharingSetting:
        """Concept: Workspace membership, room people and reviewer membership.
        Contract: saves the owner's sharing mode for the room and its yes flag in the unit of work, creating
        the setting when the owner has none, and returns the saved row for the operation's read after the
        commit.
        """

    # [DRIVEN-PORT]: SharingMemberships.request_reviewer(workspace, email)
    def request_reviewer(self, workspace: str, email: str) -> bool:
        """Concept: Workspace membership, room people and reviewer membership.
        Contract: reports whether the email belongs to a current Workspace member, admin or owner by a
        membership record.
        """

    # [DRIVEN-PORT]: SharingMemberships.set_request_reviewer(agent, reviewer)
    def set_request_reviewer(self, agent: ManagedAgent, reviewer: str | None) -> None:
        """Concept: Workspace membership, room people and reviewer membership.
        Contract: stages the selected reviewer, or none, on the loaded agent in the Workspace edit. Its
        caller commits.
        """


class SharingGrants(Protocol):
    # [DRIVEN-PORT]: SharingGrants.group_exists(workspace, group)
    def group_exists(self, workspace: str, group: str) -> bool:
        """Concept: agent and service grants.
        Contract: reports whether the Workspace has a group with that id.
        """

    # [DRIVEN-PORT]: SharingGrants.grantee_label(workspace, kind, key)
    def grantee_label(self, workspace: str, kind: str, key: str) -> str:
        """Concept: agent and service grants.
        Contract: returns a person's display name or email, an agent's display name or its name prefixed with
        `@`, or a group's name or id. It uses `access_model.grantee_label` until Sharing/Workspace push 2.
        """

    # [DRIVEN-PORT]: SharingGrants.resource_grants(workspace, resource)
    def resource_grants(self, workspace: str, resource: GrantResource) -> list[GrantRecord]:
        """Concept: agent and service grants.
        Contract: returns the active grants on the agent or service.
        """

    # [DRIVEN-PORT]: SharingGrants.direct_grants(workspace, agent)
    def direct_grants(self, workspace: str, agent: str) -> list[DirectGrantView]:
        """Concept: agent and service grants.
        Contract: returns the active grants on the agent whose grantee is a person, each with the person's
        display name, who granted it, its note, rights, expiry and creation time.
        """

    # [DRIVEN-PORT]: SharingGrants.has_direct_grant(workspace, agent, email)
    def has_direct_grant(self, workspace: str, agent: str, email: str) -> bool:
        """Concept: agent and service grants.
        Contract: reports whether the person has an active grant on the agent.
        """

    # [DRIVEN-PORT]: SharingGrants.grant_agent(workspace, agent, email, by, note)
    def grant_agent(self, workspace: str, agent: str, email: str, by: str | None, note: str | None) -> None:
        """Concept: agent and service grants.
        Contract: stages read and act on the agent for the person in the unit of work, leaving an identical
        active grant in place and flushing a new one. It refuses the built-in assistant. The permission cache
        is told of the change on commit.
        Not guaranteed: an agent wake, or an invalidation of a read already in progress.
        """

    # [DRIVEN-PORT]: SharingGrants.revoke_agent(workspace, agent, email, by)
    def revoke_agent(self, workspace: str, agent: str, email: str | None, by: str | None) -> None:
        """Concept: agent and service grants.
        Contract: stages the revocation of the person's grants on the agent in the unit of work. The
        permission cache is told of the change on commit.
        Not guaranteed: an invalidation of a read already in progress.
        """

    # [DRIVEN-PORT]: SharingGrants.revoke_room_agent(workspace, room, agent, email, by)
    def revoke_room_agent(self, workspace: str, room: Room, agent: str, email: str | None,
                          by: str | None) -> None:
        """Concept: agent and service grants.
        Contract: stages the revocation of the person's grants on the room-agent pair in the unit of work.
        The permission cache is told of the change on commit.
        Not guaranteed: an invalidation of a read already in progress.
        """

    # [DRIVEN-PORT]: SharingGrants.create_resource_grant(workspace, draft)
    def create_resource_grant(self, workspace: str, draft: ResourceGrantDraft) -> tuple[GrantRecord, bool]:
        """Concept: agent and service grants.
        Contract: stages the drafted grant in the unit of work and returns it with True, or returns an
        identical active grant with False. It refuses a grant on the built-in assistant.
        Not guaranteed: an invalidation of a read already in progress.
        """

    # [DRIVEN-PORT]: SharingGrants.revoke_resource_grant(grant, by)
    def revoke_resource_grant(self, grant: GrantRecord, by: str) -> None:
        """Concept: agent and service grants.
        Contract: stages the revocation of the loaded grant in the unit of work; a grant already revoked is
        left as it is.
        Not guaranteed: an invalidation of a read already in progress.
        """


class SharingInvites(Protocol):
    # [DRIVEN-PORT]: SharingInvites.stage(workspace, actor, email, target_kind, target_id, note)
    def stage(self, workspace: ApprovalWorkspace, actor: str | None, email: str, target_kind: str,
              target_id: str, note: str | None) -> TargetedInvite:
        """Concept: targeted Workspace invitations.
        Contract: stages and flushes a member invitation that names its room or agent, with a new token and
        the configured expiry, in the unit of work, and returns it.
        Not guaranteed: a successful acceptance. Invite acceptance and general invite management stay in
        Sharing/Workspace.
        """

    # [DRIVEN-PORT]: SharingInvites.link(token)
    def link(self, token: str) -> str:
        """Concept: targeted Workspace invitations.
        Contract: returns the invitation's address for its token.
        """

    # [DRIVEN-PORT]: SharingInvites.email(workspace, invite, actor, url)
    def email(self, workspace: ApprovalWorkspace, invite: TargetedInvite, actor: str | None, url: str) -> bool:
        """Concept: targeted Workspace invitations.
        Contract: sends the invitation email after the invite's commit and returns whether it was sent; a
        failure is logged and returns False.
        Not guaranteed: an email delivery.
        """


class AgentSharingPort(Protocol):
    # [DRIVING-PORT]: AgentSharingPort.list_agent_grants(workspace, actor, agent)
    def list_agent_grants(self, workspace: str, actor: Principal, agent: str) -> list[DirectGrantView]:
        """Use case: S1.7.
        Concept: who an agent is shared with.
        Contract: returns the people the agent is shared with directly. It refuses a missing or removed agent
        (404) and a caller who does not own the agent (403). It opens no unit of work.
        """

    # [DRIVING-PORT]: AgentSharingPort.grant_agent(workspace, actor, agent, email, note)
    def grant_agent(self, workspace: ApprovalWorkspace, actor: Principal, agent: str, email: str,
                    note: str | None) -> GrantedAgent | AgentInvitation:
        """Use case: S1.7.
        Concept: who an agent is shared with.
        Contract: in one unit of work, grants the agent to a Workspace member and stages a notification to
        them, or, for an active matching grant, returns the same receipt without another write. A grant
        changes no held work. Invite acceptance later commits the membership, the grant and the acceptance
        together. For an email that is not a member it stages a
        targeted invitation, commits, and sends the invitation email. It refuses a missing or removed agent
        (404), the built-in assistant (403), a caller who does not own the agent (403) and an invalid email
        (400).
        """

    # [DRIVING-PORT]: AgentSharingPort.revoke_agent(workspace, actor, agent, email)
    def revoke_agent(self, workspace: str, actor: Principal, agent: str, email: str) -> str | None:
        """Use case: S1.7.
        Concept: who an agent is shared with.
        Contract: in one unit of work, stamps each of the person's active direct grants on the agent
        revoked and returns the normalized email. A caller who does not own the agent, an admin included,
        gets the existing owner-or-admin refusal text. It refuses a missing or removed agent (404) and a caller who does not own it (403).
        """

    # [DRIVING-PORT]: AgentSharingPort.set_room_sharing(workspace, actor, room, mode, enabled)
    def set_room_sharing(self, workspace: str, actor: Principal, room: str, mode: SharingMode | None,
                         enabled: bool | None) -> RoomSharingView:
        """Use case: S1.9.
        Concept: how other participants of a room may ask for a person's agents.
        Contract: in one unit of work, saves the signed-in person's sharing mode for the room and returns
        the enabled switch and the mode read after the commit.
        It refuses a missing or deleted room (404), a caller who is not a signed-in person (403), a person
        who is not in the room (403), and a request that names neither a mode nor a switch (400).
        """

    # [DRIVING-PORT]: AgentSharingPort.revoke_room_agent(workspace, actor, room, agent, email)
    def revoke_room_agent(self, workspace: str, actor: Principal, room: str, agent: str, email: str) -> None:
        """Use case: S1.9.
        Concept: a person's access to an agent in one room.
        Contract: in one unit of work, revokes the person's grants on the agent in that room; a removed
        agent's room access can still be revoked. It refuses a missing or deleted room, a missing agent or a
        room the caller cannot see (404), and a caller who is not the agent's owner (403).
        """

    # [DRIVING-PORT]: AgentSharingPort.invite_room_participant(workspace, actor, room, email, note)
    def invite_room_participant(self, workspace: ApprovalWorkspace, actor: Principal, room: str,
                                email: str, note: str | None) -> AgentInvitation:
        """Use case: R2.6.
        Concept: an invitation of a person who is not a Workspace member to a room.
        Contract: stages the invitation naming the room, commits, then links it and sends the email, and
        returns the invitation with whether the email was sent. It checks neither the caller, the email nor
        the person's membership; Boundary checks those today.
        """

    # [DRIVING-PORT]: AgentSharingPort.resource_grants(workspace, resource)
    def resource_grants(self, workspace: str, resource: GrantResource) -> list[GrantRecord]:
        """Use case: S1.8.
        Concept: the grants on an agent or a service.
        Contract: returns the active grants on the resource. It refuses a caller who may not manage its
        grants (403). It opens no unit of work.
        """

    # [DRIVING-PORT]: AgentSharingPort.preview_grant(workspace, resource, grantee_kind, grantee_id)
    def preview_grant(self, workspace: ApprovalWorkspace, resource: GrantResource,
                      grantee_kind: str | None, grantee_id: str | None) -> dict:
        """Use case: S1.8.
        Concept: the grants on an agent or a service.
        Contract: checks management first, then returns what a grant on the resource (an agent or a
        service) would share, with an agent's example requests, and validates and labels the grantee when
        the request gives both its kind and its id. It refuses a caller who may not manage the grants (403), an
        unknown grantee kind, a grantee id that is not an email, or a person who is not a Workspace member
        (400), and a missing agent or group (404). It opens no unit of work.
        """

    # [DRIVING-PORT]: AgentSharingPort.grant_resource(workspace, actor, resource, query, by)
    def grant_resource(self, workspace: ApprovalWorkspace, actor: Principal, resource: GrantResource,
                       query: ResourceGrantInput, by: str) -> tuple[GrantRecord, bool]:
        """Use case: S1.8.
        Concept: the grants on an agent or a service.
        Contract: in one unit of work, stages the grant, with read and act when no rights are given, and
        returns it with whether it was created. A new grant to another person stages a notification to them.
        It checks management, then the grantee, the rights, the expiry and the budget, in that order. A
        grant on the agent gives no right on its services. It refuses as `preview_grant` does, and rights
        outside the allowed set (400).
        """

    # [DRIVING-PORT]: AgentSharingPort.revoke_resource_grant(workspace, resource, grant, administrator, by)
    def revoke_resource_grant(self, workspace: str, resource: GrantResource | None, grant: GrantRecord,
                              administrator: bool, by: str) -> bool:
        """Use case: S1.8.
        Concept: the grants on an agent or a service.
        Contract: in one unit of work, revokes the grant and returns whether it was already revoked. It
        refuses a caller who may not manage the resource's grants and, for a deleted resource, a caller who
        is not an admin (403). A refusal leaves the grant unchanged.
        """

    # [DRIVING-PORT]: AgentSharingPort.stage_request_reviewer(workspace, email, human, admin, agent, reviewer)
    def stage_request_reviewer(self, workspace: str, email: str | None, human: bool, admin: bool,
                               agent: ManagedAgent, reviewer: str) -> None:
        """Use case: S1.10.
        Concept: the reviewer of an agent's future requests.
        Contract: stages the reviewer, or none for a blank value, on the loaded agent; the Workspace edit
        commits it. It refuses a caller who is not the agent's owner or an admin (403) and a reviewer who is
        not a current Workspace member, admin or owner (400).
        """


class AgentSharing:
    def __init__(self, work: UnitOfWork, access: SharingMemberships, grants: SharingGrants,
                 invites: SharingInvites, notifications: NotificationStaging, rooms: Rooms, agents: Agents,
                 room_access: Access):
        self.work = work
        self.access = access
        self.grants = grants
        self.invites = invites
        self.notifications = notifications
        self.rooms = rooms
        self.agents = agents
        self.room_access = room_access

    def _agent(self, workspace, agent):
        member = self.agents.agent(agent)
        if member is None or member.status == "removed":
            raise SharingRefused(404, "Agent not found")
        return member

    def _room(self, name):
        room = self.rooms.room(name)
        return None if room is None or room.status == "deleted" else room

    def _owns(self, actor, member):
        return agent_owned_by(actor.kind, actor.email, actor.owner_email, member.owner_email)

    def _label(self, actor):
        if actor.email:
            return self.access.labels([actor.email]).get(actor.email) or actor.email
        return "A teammate"

    def _commit(self):
        self.work.write()
        self.work.commit()

    def list_agent_grants(self, workspace, actor, agent):
        member = self._agent(workspace, agent)
        if not self._owns(actor, member):
            raise SharingRefused(403, "Only the agent's owner or an admin can see who it is shared with")
        return self.grants.direct_grants(workspace, member.agent_name)

    def grant_agent(self, workspace, actor, agent, email, note):
        self.work.open()
        try:
            return self._grant(workspace, actor, agent, email, note)
        except Exception:
            self.work.rollback()
            raise

    def _grant(self, workspace, actor, agent, email, note):
        wid = str(workspace.id)
        member = self._agent(wid, agent)
        if member.builtin_assistant:
            raise SharingRefused(403, PERSONAL_ONLY, detail=True)
        if not self._owns(actor, member):
            raise SharingRefused(403, "Only the agent's owner or an admin can share it")
        email = normal_email(email)
        if not valid_email(email):
            raise SharingRefused(400, "A valid email is required")
        if not self.access.member(workspace, email):
            return self._invite(workspace, actor, email, "agent", member.agent_name, note)
        note = (note or "").strip() or None
        if self.grants.has_direct_grant(wid, member.agent_name, email):
            return GrantedAgent(email, already_granted=True)

        self.grants.grant_agent(wid, member.agent_name, email, actor.email, note)
        name = f"@{member.agent_name}"
        self.notifications.notify(wid, NotificationDraft(
            f"human:{actor.email}" if actor.email else "system:sharing", f"{self._label(actor)} shared {name} with you",
            note or member.purpose or f"You can now start requests with {name}.", recipient_email=email,
            kind="share", action_ref=f"agent:{member.agent_name}",
        ))
        self._commit()
        return GrantedAgent(email)

    def revoke_agent(self, workspace, actor, agent, email):
        self.work.open()
        try:
            member = self._agent(workspace, agent)
            if not self._owns(actor, member):
                raise SharingRefused(403, "Only the agent's owner or an admin can revoke access")
            email = normal_email(email)
            self.grants.revoke_agent(workspace, member.agent_name, email, actor.email)
            self._commit()
        except Exception:
            self.work.rollback()
            raise
        return email

    def set_room_sharing(self, workspace, actor, room, mode, enabled):
        self.work.open()
        try:
            row = self._room(room)
            if row is None:
                raise SharingRefused(404, "Thread not found")
            email = actor.email
            if actor.kind != "human" or not email:
                raise SharingRefused(403, "Sign in to manage sharing of your agents")
            if email not in self.access.people(row):
                raise SharingRefused(403, "Join this thread before sharing your agents")
            if mode is None and enabled is None:
                raise SharingRefused(400, "Choose no, yes, or approval")
            mode = mode or ("yes" if enabled else "no")
            setting = self.access.set_room_sharing(row, email, mode)
            self._commit()
        except Exception:
            self.work.rollback()
            raise
        return RoomSharingView(setting.enabled, setting.mode)

    def revoke_room_agent(self, workspace, actor, room, agent, email):
        self.work.open()
        try:
            row = self._room(room)
            # A removed agent's room access can still be revoked.
            member = self.agents.agent(agent)
            if not row or not member or not self.room_access.can_view_room(actor, row):
                raise SharingRefused(404, "Thread or agent not found")
            if actor.kind == "machine" or normal_email(member.owner_email) != actor.email:
                raise SharingRefused(403, "Only the agent owner can revoke this access")
            self.grants.revoke_room_agent(workspace, row, agent, normal_email(email), actor.email)
            self._commit()
        except Exception:
            self.work.rollback()
            raise

    def invite_room_participant(self, workspace, actor, room, email, note):
        self.work.open()
        try:
            return self._invite(workspace, actor, email, "channel", room, note)
        except Exception:
            self.work.rollback()
            raise

    def _invite(self, workspace, actor, email, kind, target, note):
        invite = self.invites.stage(workspace, actor.email, email, kind, target, (note or "").strip() or None)
        self._commit()
        logger.info("sharing: %s invited %s to %s %s (invite %s)", actor.email or "machine", email,
                    "thread" if kind == "channel" else "agent", target, invite.id)
        url = self.invites.link(invite.token)
        sent = self.invites.email(workspace, invite, actor.email, url)
        return AgentInvitation(invite.email, invite.token, url, sent)

    def _require_grant_manager(self, workspace, resource):
        if not self.access.can_manage_grant(workspace, resource):
            raise SharingRefused(403, "Only the owner, an admin, or someone with the share right can manage access")

    def resource_grants(self, workspace, resource):
        self._require_grant_manager(workspace, resource)
        return self.grants.resource_grants(workspace, resource)

    def preview_grant(self, workspace, resource, grantee_kind, grantee_id):
        wid = str(workspace.id)
        self._require_grant_manager(wid, resource)
        title = resource.title
        items = [{"kind": resource.kind, "id": resource.id, "title": title}]
        if isinstance(resource, AgentGrantResource):
            items.extend({"kind": "example_request", "id": f"{resource.id}#{index}", "title": example}
                         for index, example in enumerate(resource.examples))
        result = {"resource_kind": resource.kind, "resource_id": resource.id, "title": title, "items": items}
        if grantee_kind and grantee_id:
            kind, key = self._resource_grantee(workspace, grantee_kind, grantee_id)
            result["grantee"] = {"kind": kind, "id": key, "label": self.grants.grantee_label(wid, kind, key)}
        return result

    def _resource_grantee(self, workspace, kind, key):
        kind = kind.strip().lower()
        if kind not in GRANTEE_KINDS:
            raise SharingRefused(400, f"grantee_kind must be one of {', '.join(GRANTEE_KINDS)}")
        if kind == "human":
            email = normal_email(key)
            if not email or "@" not in email:
                raise SharingRefused(400, "grantee_id must be an email")
            if not self.access.member(workspace, email):
                raise SharingRefused(400, "That person is not a member of this workspace — invite them first")
            return kind, email
        key = key.strip()
        if kind == "agent":
            self._agent(str(workspace.id), key)
        elif not self.grants.group_exists(str(workspace.id), key):
            raise SharingRefused(404, "Group not found")
        return kind, key

    def grant_resource(self, workspace, actor, resource, query, by):
        self.work.open()
        try:
            wid = str(workspace.id)
            self._require_grant_manager(wid, resource)
            kind, key = self._resource_grantee(workspace, query.grantee_kind, query.grantee_id)
            supplied = {value.strip().lower() for value in query.rights or []}
            if supplied.difference(GRANT_RIGHTS):
                raise SharingRefused(400, f"rights must be a subset of {list(GRANT_RIGHTS)}")
            rights = [right for right in GRANT_RIGHTS if right in supplied] or ["read", "act"]
            draft = ResourceGrantDraft(resource.kind, resource.id, kind, key, rights, query.scope,
                                       grant_expiry(query.expires_at), grant_budget(query.budget), by,
                                       (query.note or "").strip() or None)
            grant, created = self.grants.create_resource_grant(wid, draft)
            if created and draft.grantee_kind == "human" and draft.grantee_id != actor.email:
                title = resource.title
                self.notifications.notify(wid, NotificationDraft(
                    f"human:{actor.email}" if actor.email else "system:sharing",
                    f"{self._label(actor)} shared the {draft.resource_kind} “{title}” with you",
                    draft.note or f"You can now access “{title}”.", recipient_email=draft.grantee_id,
                    kind="share", action_ref=f"{draft.resource_kind}:{draft.resource_id}",
                ))
            self._commit()
        except Exception:
            self.work.rollback()
            raise
        return grant, created

    def revoke_resource_grant(self, workspace, resource, grant, administrator, by):
        self.work.open()
        try:
            if resource is not None:
                self._require_grant_manager(workspace, resource)
            elif not administrator:
                raise SharingRefused(403, "Only an admin can revoke a grant on a deleted resource")
            already = grant.revoked_at is not None
            self.grants.revoke_resource_grant(grant, by)
            self._commit()
        except Exception:
            self.work.rollback()
            raise
        return already

    def stage_request_reviewer(self, workspace, email, human, admin, agent, reviewer):
        owner = bool(email) and (agent.owner_email or "").lower() == email
        if not human or not (owner or admin):
            raise SharingRefused(403, "Only the agent's owner or an admin may set request approval")
        reviewer = reviewer.strip().lower() or None
        if reviewer and not self.access.request_reviewer(workspace, reviewer):
            raise SharingRefused(400, "Choose a current workspace member, admin or owner")
        self.access.set_request_reviewer(agent, reviewer)
