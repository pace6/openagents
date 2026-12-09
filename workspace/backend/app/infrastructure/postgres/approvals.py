"""Approval reads and writes on the session selected by the entry."""

import logging
from copy import deepcopy
from dataclasses import fields
from datetime import datetime, timezone

from openagents.core.onm_events import Event
from openagents.core.onm_mods import EventRejected
from sqlalchemy import func, select

from app.infrastructure.postgres.access_identity import resolve_current_user
from app.business.approval_cards import STATUS_PENDING, serialize
from app.business.approval_policy import RISKS, normalize_email
from app.business.approvals import HeldApprovalKind, PublicArtifactApproval, SpecialApprovalKind
from app.business.conversations import ApprovedTarget, Message
from app.business.direct_messages import NO_RESPONSE
from app.business.room_messages import RoomAddress, RoomMessageStaging, RoomPostMessage
from app.infrastructure.postgres.access import PostgresSharedEventAccess
from app.infrastructure.postgres.conversations import _scope_state
from app.models import (
    ApprovalPolicy, ApprovalRequest, CloudAgentConfig, NotificationRecord, User, Workspace, WorkspaceMember,
    WorkspaceMembership,
)
from app.services.approval_cards import linked_task
from app.services.event_store import EventStore, ReceiptId, Service

logger = logging.getLogger("app.boundary.event_access")


def _db():
    return _scope_state.get().store.db


def agent_owner_email(db, workspace_id: str, agent: str) -> str | None:
    row = db.scalars(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.agent_name == agent,
    )).one_or_none()
    return normalize_email(row.owner_email) if row else None


def approval_policy_row(db, workspace_id, scope):
    return db.scalars(select(ApprovalPolicy).where(
        ApprovalPolicy.workspace_id == workspace_id, ApprovalPolicy.channel_name == scope,
    )).one_or_none()


def replace_approval_policy(db, workspace, scope, rules, editor):
    row = approval_policy_row(db, workspace, scope)
    if row is None:
        row = ApprovalPolicy(workspace_id=workspace, channel_name=scope, rules=rules, updated_by=editor)
        db.add(row)
    else:
        row.rules = rules
        row.updated_by = editor
        row.updated_at = datetime.now(timezone.utc)
    db.flush()
    return row


class PostgresApprovals:
    def get(self, workspace, approval_id, requesting_agent=None):
        db = _db()
        if requesting_agent is not None:
            return db.get(ApprovalRequest, approval_id)
        return db.scalars(self._by_id(workspace, approval_id)).one_or_none()

    def lock(self, workspace, approval_id):
        return _db().scalars(self._by_id(workspace, approval_id).with_for_update()).one_or_none()

    def _by_id(self, workspace, approval_id):
        return select(ApprovalRequest).where(ApprovalRequest.workspace_id == workspace, ApprovalRequest.id == approval_id)

    def page(self, workspace, query):
        row = ApprovalRequest
        selection = select(row).where(row.workspace_id == workspace)
        if query.status:
            selection = selection.where(row.status == query.status)
        if query.room:
            selection = selection.where(row.channel_name == query.room)
        if query.kind is not None:
            selection = selection.where(row.kind == query.kind)
        if query.assignee is not None:
            selection = selection.where(row.assignee_email == query.assignee)
        return _db().scalars(selection.order_by(row.created_at.desc()).limit(query.limit)).all()

    def pending_by_agent(self, workspace):
        row = ApprovalRequest
        agents = _db().scalars(select(row.requested_by).where(row.workspace_id == workspace, row.status == STATUS_PENDING))
        counts = {}
        for agent in agents:
            counts[agent] = counts.get(agent, 0) + 1
        return counts

    def due(self, cutoff):
        row = ApprovalRequest
        return _db().scalars(select(row).where(
            row.status == STATUS_PENDING, row.expires_at.is_not(None), row.expires_at <= cutoff,
        )).all()

    def discussion(self, workspace, rooms):
        row = ApprovalRequest
        return _db().scalars(select(row).where(
            row.workspace_id == workspace, row.channel_name.in_(set(rooms)), row.kind == HeldApprovalKind.ISSUE_REQUEST,
        )).all()

    def in_rooms(self, workspace, rooms):
        row = ApprovalRequest
        return _db().scalars(select(row).where(
            row.workspace_id == workspace, row.channel_name.in_(rooms), row.status == STATUS_PENDING,
        )).all()

    def statuses(self, workspace, ids):
        row = ApprovalRequest
        return dict(_db().execute(select(row.id, row.status).where(row.workspace_id == workspace, row.id.in_(ids))).all())

    def badge_pending(self, email):
        return _db().execute(select(func.count(func.distinct(ApprovalRequest.id))).select_from(NotificationRecord).join(
            ApprovalRequest, ApprovalRequest.id == NotificationRecord.action_ref,
        ).where(
            NotificationRecord.recipient_email == email,
            NotificationRecord.kind == "approval",
            ApprovalRequest.status == STATUS_PENDING,
        )).scalar() or 0

    def create(self, workspace, request, values):
        row = ApprovalRequest(workspace_id=workspace, channel_name=request.room, requested_by=request.agent,
                              kind=request.kind, action=request.action.strip(),
                              details=(request.details or "").strip() or None,
                              risk=request.risk if request.risk in RISKS else None, **values)
        return self._insert(row)

    def create_held(self, workspace, draft):
        return self._insert(ApprovalRequest(
            workspace_id=workspace, channel_name=draft.room, requested_by=draft.agent,
            kind=draft.kind, action=draft.action, details=draft.details, required_role="any",
            assignee_email=draft.assignee, status=STATUS_PENDING, policy_requirements=draft.requirements,
        ))

    def create_public_artifact(self, workspace, draft):
        return self._insert(ApprovalRequest(
            workspace_id=workspace, channel_name=draft.room, requested_by=draft.agent,
            kind=SpecialApprovalKind.PUBLIC_SHARE, action=draft.action, details=draft.details,
            risk="medium", required_role="any", assignee_email=None, status=STATUS_PENDING,
            policy_requirements=draft.requirements,
        ))

    def _insert(self, row):
        db = _db()
        db.add(row)
        db.flush()
        return row

    def update(self, approval, change):
        for name, value in change.items():
            setattr(approval, name, value)

    def flush(self):
        _db().flush()


class PostgresPublicArtifactApprovals:
    def __init__(self, staging: PostgresApprovals):
        self.staging = staging

    def value(self, row):
        _scope_state.get().public_approval_rows[row.id] = row
        values = {field.name: getattr(row, field.name) for field in fields(PublicArtifactApproval)}
        values["policy_requirements"] = deepcopy(values["policy_requirements"])
        return PublicArtifactApproval(**values)

    def pending(self, workspace, room, artifact_id):
        row = _db().scalars(select(ApprovalRequest).where(
            ApprovalRequest.workspace_id == workspace, ApprovalRequest.channel_name == room,
            ApprovalRequest.kind == SpecialApprovalKind.PUBLIC_SHARE, ApprovalRequest.status == STATUS_PENDING,
            ApprovalRequest.policy_requirements["share_artifact_id"].as_string() == artifact_id,
        )).first()
        return self.value(row) if row is not None else None

    def stage_request(self, workspace, draft):
        row = self.staging.create_public_artifact(workspace, draft)
        return self.value(row)

    def agent_owner(self, workspace, agent):
        return agent_owner_email(_db(), workspace, agent)

    def receipt(self, approval):
        row = _scope_state.get().public_approval_rows[approval.id]
        return serialize(row, owner_email=self.agent_owner(row.workspace_id, row.requested_by))

    def stage_change(self, approval, change):
        self.staging.update(_scope_state.get().public_approval_rows[approval.id], change)

    def flush(self):
        self.staging.flush()


class PostgresApprovalPolicies:
    def read(self, workspace, scope):
        return approval_policy_row(_db(), workspace, scope)

    def replace(self, workspace, scope, rules, editor):
        return replace_approval_policy(_db(), workspace, scope, rules, editor)


class PostgresApprovalAccess(PostgresSharedEventAccess):
    def agent_owner(self, workspace, agent):
        return agent_owner_email(_db(), workspace, agent)

    def owners(self, workspace):
        members = _db().execute(select(WorkspaceMember.agent_name, WorkspaceMember.owner_email).where(
            WorkspaceMember.workspace_id == workspace,
        )).all()
        return {name: normalize_email(owner) for name, owner in members}

    def reviewers(self, workspace):
        return _db().execute(select(User.email, WorkspaceMembership.role).join(
            WorkspaceMembership, WorkspaceMembership.user_id == User.id,
        ).where(WorkspaceMembership.workspace_id == workspace)).all()

    def reviewer_role(self, workspace, email):
        return _db().scalars(select(WorkspaceMembership.role).join(User, User.id == WorkspaceMembership.user_id).where(
            WorkspaceMembership.workspace_id == workspace, User.email == email,
        )).one_or_none()

    def policy_editor(self, caller):
        user = resolve_current_user(_db(), caller.authorization)
        return user.email if user else "token"


class PostgresApprovalSubjects:
    def workspace(self, workspace):
        return _db().get(Workspace, workspace)

    def task(self, workspace, room):
        return linked_task(_db(), workspace, room)

    def park(self, task):
        task.status = "need_input"

    def unpark(self, task):
        task.status = "in_progress"

    def decision_delivery(self, approval, hosted_only):
        db = _db()
        if hosted_only:
            hosted = db.execute(select(CloudAgentConfig.id).where(
                CloudAgentConfig.workspace_id == str(approval.workspace_id),
                CloudAgentConfig.agent_name == approval.requested_by, CloudAgentConfig.status == "active",
            )).first()
            if hosted is None or not approval.resolution_event_id:
                return None
        event_id = approval.resolution_event_id
        event = EventStore(db, approval.workspace_id, Service()).get_events(ReceiptId(event_id)).get(event_id)
        if event is None:
            return None
        return Message(event.id, str(approval.workspace_id), event.type, event.source, event.target,
                       event.timestamp, event.payload, event.metadata_, event.visibility)


class PostgresApprovalMessages:
    def __init__(self, rooms: RoomMessageStaging, open_room_scope, schedule):
        self.rooms = rooms
        self.open_room_scope = open_room_scope
        self.schedule = schedule

    def prepare(self, workspace, draft):
        metadata = {"approval_id": draft.approval_id}
        if draft.targets:
            metadata["target_agents"] = list(draft.targets)
        else:
            metadata["target_agents"] = [NO_RESPONSE]
        address = RoomAddress(f"channel/{draft.room}")
        event = Event(type="workspace.message.posted", source=draft.source, target=address,
                      payload=draft.payload, metadata=metadata)
        return RoomPostMessage(event.id, str(workspace.id), event.type, event.source, address,
                               event.timestamp, event.payload, event.metadata, event.visibility)

    def refused(self, workspace):
        logger.warning("auth: rejected unauthorized/insufficient-role event for workspace %s", workspace.id)

    async def stage(self, workspace, message, *, pinned):
        try:
            with self.open_room_scope(_db(), workspace.id, parent_owns_commit=True, schedule=self.schedule,
                                      token=workspace.password_hash, bearer=None, collect_notices=False):
                await self.rooms.stage_message(message, ApprovedTarget(pinned) if pinned else None)
        except EventRejected:
            if pinned:
                raise
            return False
        return True
