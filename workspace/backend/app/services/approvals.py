"""Approval projection for the consent and artifact paths that still own their requests."""

from sqlalchemy import func, select

from app.business.approval_cards import (
    STATUS_APPROVED, STATUS_PENDING, request_text as _request_text, resolution_text as _resolution_text, serialize,
)
from app.business.approval_policy import normalize_email as _norm_email
from app.models import ApprovalRequest, NotificationRecord, WorkspaceMember
from app.services.approval_cards import linked_task as _linked_task


def agent_owner_email(db, workspace_id: str, agent: str) -> str | None:
    row = db.scalars(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.agent_name == agent,
    )).one_or_none()
    return _norm_email(row.owner_email) if row else None


def serialize_with_owner(db, approval, *, requester_email=None):
    return serialize(approval, owner_email=agent_owner_email(db, approval.workspace_id, approval.requested_by),
                     requester_email=requester_email)


def badge_pending(db, email: str) -> int:
    return db.execute(select(func.count(func.distinct(ApprovalRequest.id))).select_from(NotificationRecord).join(
        ApprovalRequest, ApprovalRequest.id == NotificationRecord.action_ref,
    ).where(
        NotificationRecord.recipient_email == email,
        NotificationRecord.kind == "approval",
        ApprovalRequest.status == STATUS_PENDING,
    )).scalar() or 0
