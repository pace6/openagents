"""Owner-controlled sharing settings, grants and targeted invitations."""

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from app.business.approvals import ApprovalWorkspace
from app.business.conversations import UnitOfWork
from app.business.notifications import NotificationDraft, NotificationStaging
from app.business.room_names import PERSONAL_ONLY
from app.business.sharing import RequestAgent, RequestRoom, SharingDecisionRefused, SharingMode, agent_owned_by


logger = logging.getLogger("app.routers.sharing")


@dataclass(frozen=True)
class SharingActor:
    kind: str
    email: str | None
    owner_email: str | None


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
    def agent(self, workspace: str, name: str, *, active: bool = True) -> ManagedAgent | None: ...

    def personal(self, workspace: str, agent: str) -> bool: ...

    def member(self, workspace: ApprovalWorkspace, email: str) -> bool: ...

    def labels(self, emails: Sequence[str]) -> dict[str, str | None]: ...

    def room(self, workspace: str, name: str) -> RequestRoom | None: ...

    def visible(self, workspace: str, room: RequestRoom) -> bool: ...

    def people(self, room: RequestRoom) -> Collection[str]: ...

    def set_room_sharing(self, room: RequestRoom, owner: str, mode: SharingMode) -> None: ...

    def request_reviewer(self, workspace: str, email: str) -> bool: ...

    def set_request_reviewer(self, agent: ManagedAgent, reviewer: str | None) -> None: ...


class SharingGrants(Protocol):
    def direct_grants(self, workspace: str, agent: str) -> list[DirectGrantView]: ...

    def has_direct_grant(self, workspace: str, agent: str, email: str) -> bool: ...

    def grant_agent(self, workspace: str, agent: str, email: str, by: str | None, note: str | None) -> None: ...

    def revoke_agent(self, workspace: str, agent: str, email: str | None, by: str | None) -> None: ...

    def revoke_room_agent(self, workspace: str, room: RequestRoom, agent: str, email: str | None,
                          by: str | None) -> None: ...

    def create_resource_grant(self, workspace: str, draft: ResourceGrantDraft) -> tuple[GrantRecord, bool]: ...

    def revoke_resource_grant(self, grant: GrantRecord, by: str) -> None: ...


class SharingInvites(Protocol):
    def stage(self, workspace: ApprovalWorkspace, actor: str | None, email: str, target_kind: str,
              target_id: str, note: str | None) -> TargetedInvite: ...

    def link(self, token: str) -> str: ...

    def email(self, workspace: ApprovalWorkspace, invite: TargetedInvite, actor: str | None, url: str) -> bool: ...


class AgentSharingPort(Protocol):
    def list_agent_grants(self, workspace: str, actor: SharingActor, agent: str) -> list[DirectGrantView]: ...

    def grant_agent(self, workspace: ApprovalWorkspace, actor: SharingActor, agent: str, email: str,
                    note: str | None) -> GrantedAgent | AgentInvitation: ...

    def revoke_agent(self, workspace: str, actor: SharingActor, agent: str, email: str) -> str | None: ...

    def set_room_sharing(self, workspace: str, actor: SharingActor, room: str, mode: SharingMode | None,
                         enabled: bool | None) -> SharingMode: ...

    def revoke_room_agent(self, workspace: str, actor: SharingActor, room: str, agent: str, email: str) -> None: ...

    def invite_room_participant(self, workspace: ApprovalWorkspace, actor: SharingActor, room: str,
                                email: str, note: str | None) -> AgentInvitation: ...

    def grant_resource(self, workspace: str, actor: SharingActor, draft: ResourceGrantDraft,
                       title: str) -> tuple[GrantRecord, bool]: ...

    def revoke_resource_grant(self, grant: GrantRecord, by: str) -> bool: ...

    def stage_request_reviewer(self, workspace: str, email: str | None, human: bool, admin: bool,
                               agent: ManagedAgent, reviewer: str) -> None: ...


class AgentSharing:
    def __init__(self, work: UnitOfWork, access: SharingMemberships, grants: SharingGrants,
                 invites: SharingInvites, notifications: NotificationStaging):
        self.work = work
        self.access = access
        self.grants = grants
        self.invites = invites
        self.notifications = notifications

    def _agent(self, workspace, agent):
        member = self.access.agent(workspace, agent)
        if member is None:
            raise SharingRefused(404, "Agent not found")
        return member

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
        if self.access.personal(wid, agent):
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
            row = self.access.room(workspace, room)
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
            self.access.set_room_sharing(row, email, mode)
            self._commit()
        except Exception:
            self.work.rollback()
            raise
        return mode

    def revoke_room_agent(self, workspace, actor, room, agent, email):
        self.work.open()
        try:
            row = self.access.room(workspace, room)
            member = self.access.agent(workspace, agent, active=False)
            if not row or not member or not self.access.visible(workspace, row):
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

    def grant_resource(self, workspace, actor, draft, title):
        self.work.open()
        try:
            grant, created = self.grants.create_resource_grant(workspace, draft)
            if created and draft.grantee_kind == "human" and draft.grantee_id != actor.email:
                self.notifications.notify(workspace, NotificationDraft(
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

    def revoke_resource_grant(self, grant, by):
        self.work.open()
        try:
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
