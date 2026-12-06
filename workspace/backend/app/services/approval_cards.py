"""Read and render the approval card shared by service requests and other approvals."""

from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ApprovalRequest, KanbanTask


POLICY_ANY = "any"          # any human member of the workspace
POLICY_ADMIN = "admin"      # admin or owner
POLICY_OWNER = "owner"      # owner only
CLASS_APPROVAL = "approval"
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
TASK_CHANNEL_PREFIX = "task:"


def normalize_email(email: Optional[str]) -> Optional[str]:
    e = (email or "").strip().lower()
    return e or None


def kind_class(kind: str) -> str:
    """The notification/card class for an approval kind."""
    return CLASS_APPROVAL


def serialize(a: ApprovalRequest, *, owner_email: Optional[str] = None,
              requester_email: Optional[str] = None) -> dict:
    """JSON shape of a request.

    ``owner_email`` is the requesting agent's owner (looked up by the caller —
    see ``serialize_with_owner``). ``requester_email`` is the person whose
    message triggered the agent; it is not stored, so it only appears in the
    thread payload posted at creation time.
    """
    return {
        "id": a.id,
        "channel_name": a.channel_name,
        "requested_by": a.requested_by,
        "kind": a.kind,
        "kind_class": kind_class(a.kind),
        "action": a.action,
        "details": a.details,
        "risk": a.risk,
        "required_role": a.required_role,
        "assignee_email": a.assignee_email,
        "policy_requirements": a.policy_requirements,
        "owner_email": owner_email,
        "requester_email": normalize_email(requester_email),
        "status": a.status,
        "resolved_by": a.resolved_by,
        "resolved_by_role": a.resolved_by_role,
        "resolved_at": a.resolved_at.isoformat() if a.resolved_at else None,
        "note": a.note,
        "request_event_id": a.request_event_id,
        "resolution_event_id": a.resolution_event_id,
        "expires_at": a.expires_at.isoformat() if a.expires_at else None,
        "created_at": a.created_at.isoformat() if a.created_at else None,
    }


def linked_task(db: Session, workspace_id: str, channel_name: str) -> Optional[KanbanTask]:
    if not channel_name.startswith(TASK_CHANNEL_PREFIX):
        return None
    return db.execute(
        select(KanbanTask).where(
            KanbanTask.workspace_id == workspace_id,
            KanbanTask.channel_name == channel_name,
        )
    ).scalar_one_or_none()


def request_reviewer_label(a: ApprovalRequest) -> str:
    requirements = a.policy_requirements or {}
    if requirements.get("members"):
        people = ", ".join(requirements["members"])
        if requirements.get("role_required"):
            people += " + " + {"any": "a member", "admin": "an Admin", "owner": "the Owner"}[requirements["role_required"]]
        return people
    if a.assignee_email:
        return a.assignee_email
    return {POLICY_ANY: "any member", POLICY_ADMIN: "an Admin", POLICY_OWNER: "the Owner"}.get(a.required_role, "a person")


def request_text(a: ApprovalRequest, requester_email: Optional[str] = None) -> str:
    """Plain-text rendering of the request — what history readers (other
    agents, bridges, search) see. The web UI renders the structured card."""
    who = request_reviewer_label(a)
    lines = [f"🔐 **Approval requested · {a.action}**"]
    if requester_email:
        lines.append(f"_asked while working on a request from {requester_email}_")
    if a.details:
        lines.append(f"```\n{a.details}\n```")
    meta = [f"kind: {a.kind}"]
    if a.risk:
        meta.append(f"risk: {a.risk}")
    if a.status == STATUS_PENDING:
        meta.append(f"needs: {who}")
    elif a.resolved_by == "policy":
        meta.append("auto-" + ("approved" if a.status == STATUS_APPROVED else "rejected") + " by policy")
    if a.note:
        lines.append(a.note)
    lines.append(" · ".join(meta))
    return "\n".join(lines)
