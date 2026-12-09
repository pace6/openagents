"""Sharing grants, settings and invite staging on the request's session."""

import logging
import secrets
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app.business.agent_sharing import DirectGrantView, TargetedInvite
from app.config import config
from app.infrastructure.postgres.agent_consent import PostgresConsentAccess
from app.infrastructure.postgres.conversations import _scope_state
from app.models import ChannelAgentSharing, SecurityGroup, User, WorkspaceInvite, WorkspaceMember, WorkspaceMembership
from app.infrastructure.postgres.access_resources import Resource, active_grants, can_manage, grantee_label
from app.services.access_model import create_grant, revoke_grant, revoke_grants
from app.services.personal_assistant import is_yumi


logger = logging.getLogger("app.routers.sharing")


def _db():
    return _scope_state.get().store.db


class PostgresSharingMemberships(PostgresConsentAccess):
    def can_manage_grant(self, workspace, resource):
        store = _scope_state.get().store
        loaded = Resource(resource.kind, resource.id, resource.owner, None)
        return can_manage(store.db, store.authority.principal, loaded, workspace)

    def agent(self, workspace, name, *, active=True):
        query = select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace, WorkspaceMember.agent_name == name,
        )
        if active:
            query = query.where(WorkspaceMember.status != "removed")
        return _db().execute(query).scalar_one_or_none()

    def personal(self, workspace, agent):
        return is_yumi(_db(), workspace, agent)

    def labels(self, emails):
        return _labels(_db(), emails)

    def set_room_sharing(self, room, owner, mode):
        db = _db()
        setting = db.get(ChannelAgentSharing, (room.id, owner))
        if setting is None:
            setting = ChannelAgentSharing(channel_id=room.id, owner_email=owner)
            db.add(setting)
        setting.mode = mode
        setting.enabled = mode == "yes"
        return setting

    def request_reviewer(self, workspace, email):
        return bool(_db().execute(select(User.email).join(WorkspaceMembership, WorkspaceMembership.user_id == User.id).where(
            WorkspaceMembership.workspace_id == workspace, func.lower(User.email) == email,
            WorkspaceMembership.role.in_(["member", "admin", "owner"]),
        )).scalar_one_or_none())

    def set_request_reviewer(self, agent, reviewer):
        agent.request_approver_email = reviewer


def _labels(db, emails):
    unique = {email for email in emails if email}
    if not unique:
        return {}
    return dict(db.execute(select(User.email, User.display_name).where(User.email.in_(unique))).all())


class PostgresSharingGrants:
    def group_exists(self, workspace, group):
        return _db().scalar(select(SecurityGroup.id).where(
            SecurityGroup.workspace_id == workspace, SecurityGroup.id == group,
        )) is not None

    def resource_grants(self, workspace, resource):
        return active_grants(_db(), workspace, resource.kind, resource.id)

    def grantee_label(self, workspace, kind, key):
        return grantee_label(_db(), workspace, kind, key)

    def _direct(self, workspace, agent, email=None):
        grantee = ("human", email) if email else None
        return [grant for grant in active_grants(_db(), workspace, "agent", agent, grantee)
                if grant.grantee_kind == "human"]

    def direct_grants(self, workspace, agent):
        grants = self._direct(workspace, agent)
        names = _labels(_db(), [grant.grantee_id for grant in grants])
        return [DirectGrantView(grant.id, grant.grantee_id, names.get(grant.grantee_id), grant.granted_by,
                                grant.note, list(grant.rights or []), grant.expires_at, grant.created_at)
                for grant in grants]

    def has_direct_grant(self, workspace, agent, email):
        return bool(self._direct(workspace, agent, email))

    def grant_agent(self, workspace, agent, email, by, note):
        create_grant(_db(), workspace, resource_kind="agent", resource_id=agent, grantee_kind="human",
                     grantee_id=email, rights=["read", "act"], granted_by=by, note=note)

    def revoke_agent(self, workspace, agent, email, by):
        revoke_grants(_db(), workspace, resource_kind="agent", resource_id=agent,
                      grantee_kind="human", grantee_id=email, by=by)

    def revoke_room_agent(self, workspace, room, agent, email, by):
        revoke_grants(_db(), workspace, resource_kind="thread_agent", resource_id=f"{room.id}:{agent}",
                      grantee_kind="human", grantee_id=email, by=by)

    def create_resource_grant(self, workspace, draft):
        return create_grant(_db(), workspace, **asdict(draft))

    def revoke_resource_grant(self, grant, by):
        revoke_grant(_db(), grant, by)


class PostgresSharingInvites:
    def stage(self, workspace, actor, email, target_kind, target_id, note):
        invite = WorkspaceInvite(
            workspace_id=workspace.id, token=secrets.token_urlsafe(32), email=email, role="member", created_by=actor,
            expires_at=datetime.now(timezone.utc) + timedelta(days=config.INVITE_TTL_DAYS),
            target_kind=target_kind, target_id=target_id, note=note,
        )
        db = _db()
        db.add(invite)
        db.flush()
        return TargetedInvite(str(invite.id), invite.email, invite.role, invite.token)

    def link(self, token):
        return f"{config.FRONTEND_BASE_URL}/invite/{token}"

    def email(self, workspace, invite, actor, url):
        try:
            from app.services.email import send_invite_email

            return send_invite_email(to=invite.email, workspace_name=workspace.name, role=invite.role, invite_url=url,
                                     invited_by=(_labels(_db(), [actor]).get(actor) or actor) if actor else None)
        except Exception:
            logger.warning("sharing: invite email failed for %s", invite.email, exc_info=True)
            return False
