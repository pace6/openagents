"""Human-readable approval cards and their shared projection."""

from app.business.approval_policy import POLICY_ADMIN, POLICY_ANY, POLICY_OWNER, normalize_email

CLASS_APPROVAL = "approval"
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"


def kind_class(kind: str) -> str:
    return CLASS_APPROVAL


def serialize(a, *, owner_email: str | None = None, requester_email: str | None = None) -> dict:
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


def request_reviewer_label(a) -> str:
    requirements = a.policy_requirements or {}
    if requirements.get("members"):
        people = ", ".join(requirements["members"])
        if requirements.get("role_required"):
            people += " + " + {"any": "a member", "admin": "an Admin", "owner": "the Owner"}[requirements["role_required"]]
        return people
    if a.assignee_email:
        return a.assignee_email
    return {POLICY_ANY: "any member", POLICY_ADMIN: "an Admin", POLICY_OWNER: "the Owner"}.get(a.required_role, "a person")


def request_text(a, requester_email: str | None = None) -> str:
    lines = [f"🔐 **Approval requested · {a.action}**"]
    if requester_email:
        lines.append(f"_asked while working on a request from {requester_email}_")
    if a.details:
        lines.append(f"```\n{a.details}\n```")
    meta = [f"kind: {a.kind}"]
    if a.risk:
        meta.append(f"risk: {a.risk}")
    if a.status == STATUS_PENDING:
        meta.append(f"needs: {request_reviewer_label(a)}")
    elif a.resolved_by == "policy":
        meta.append("auto-" + ("approved" if a.status == STATUS_APPROVED else "rejected") + " by policy")
    if a.note:
        lines.append(a.note)
    lines.append(" · ".join(meta))
    return "\n".join(lines)


def resolution_text(a, actor_label: str) -> str:
    verdict = "✅ Approved" if a.status == STATUS_APPROVED else "❌ Rejected"
    text = f"@{a.requested_by} {verdict}: {a.action}"
    if a.note:
        text += f"\n{a.note}"
    return text


def notification_copy(a, requester_email: str | None) -> tuple[str, str]:
    via = f" (while handling a request from {requester_email})" if requester_email else ""
    requirements = a.policy_requirements or {}
    if requirements.get("members"):
        who = request_reviewer_label(a)
    elif requirements.get("owner_only"):
        who = "its owner"
    else:
        who = {POLICY_ADMIN: "an Admin", POLICY_OWNER: "the Owner"}.get(a.required_role, "someone")
    return f"Approval requested · {a.action}", f"{a.requested_by} needs {who} to approve{via}: {a.action}"
