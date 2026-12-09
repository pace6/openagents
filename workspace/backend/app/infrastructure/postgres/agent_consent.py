"""Read consent facts and write Approval consent records on the caller's session."""

from sqlalchemy import select

from app.business.agent_consent import ConsentScope
from app.infrastructure.postgres.approvals import agent_owner_email
from app.infrastructure.postgres.conversations import _scope_state
from app.infrastructure.postgres.request_rights import room_request_access
from app.models import ApprovalRequest, Channel, ChannelMember, User, WorkspaceMember
from app.infrastructure.postgres.access_resources import (
    can_view_channel,
    channel_participant_emails,
    is_workspace_member,
)
from app.services.access_model import create_grant


def _store():
    return _scope_state.get().store


class PostgresConsentAccess:
    def room(self, workspace, name):
        return _store().db.execute(select(Channel).where(
            Channel.workspace_id == workspace, Channel.name == name, Channel.status != "deleted",
        )).scalar_one_or_none()

    def visible(self, workspace, room):
        store = _store()
        return can_view_channel(store.db, workspace, store.authority.principal, room)

    def lock_agent(self, workspace, name):
        return _store().db.execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace, WorkspaceMember.agent_name == name,
        ).with_for_update()).scalar_one_or_none()

    def people(self, room):
        return channel_participant_emails(_store().db, room)

    def attached(self, room, agent):
        return _store().db.get(ChannelMember, (room.id, agent)) is not None

    def member(self, workspace, email):
        return is_workspace_member(_store().db, workspace, email)

    def label(self, email):
        names = dict(_store().db.execute(select(User.email, User.display_name).where(User.email.in_([email]))).all())
        return names.get(email) or email

    def owner(self, workspace, agent):
        return agent_owner_email(_store().db, workspace, agent)

    def request_access(self, workspace, room, agent, email):
        return room_request_access(_store().db, workspace, room, agent, email)


class PostgresConsentRequests:
    def _pending(self, workspace, room, person):
        return select(ApprovalRequest).where(
            ApprovalRequest.workspace_id == workspace,
            ApprovalRequest.channel_name == room,
            ApprovalRequest.status == "pending",
            ApprovalRequest.policy_requirements["share_requester"].as_string() == person,
        )

    def pending(self, workspace, room, agent, person, scope):
        return _store().db.scalars(self._pending(workspace, room, person).where(
            ApprovalRequest.requested_by == agent, ApprovalRequest.kind == scope,
        )).first()

    def pending_for_agents(self, workspace, room, agents, person):
        statement = self._pending(workspace, room, person).with_only_columns(
            ApprovalRequest.requested_by, ApprovalRequest.kind,
        ).where(ApprovalRequest.requested_by.in_(agents), ApprovalRequest.kind.in_(tuple(ConsentScope)))
        direct, thread = set(), set()
        for name, kind in _store().db.execute(statement):
            (direct if kind == ConsentScope.DIRECT else thread).add(name)
        return direct, thread

    def create(self, workspace, draft):
        request = ApprovalRequest(workspace_id=workspace, channel_name=draft.room,
            requested_by=draft.agent, kind=draft.scope, action=draft.action, details=draft.details,
            required_role="any", assignee_email=draft.owner, status="pending",
            policy_requirements={"members": [draft.owner], "approved_by": [], "role_required": None,
                                 "role_approved": False, "share_requester": draft.requester, "agent_owner": draft.owner,
                                 "share_scope": "thread" if draft.scope == ConsentScope.ROOM else "direct"})
        db = _store().db
        db.add(request)
        db.flush()
        return request

    def request_card(self, request, card_id):
        request.request_event_id = card_id

    def decision_card(self, request, card_id):
        request.resolution_event_id = card_id


class PostgresConsentGrants:
    def grant(self, workspace, scope, room, agent, requester, owner, note):
        thread = scope == ConsentScope.ROOM
        create_grant(_store().db, workspace, resource_kind="thread_agent" if thread else "agent",
                     resource_id=f"{room.id}:{agent}" if thread else agent, grantee_kind="human",
                     grantee_id=requester, rights=["read", "act"], granted_by=f"human:{owner}", note=note)
