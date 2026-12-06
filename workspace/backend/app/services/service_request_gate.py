"""Stage service-request approvals with the message that triggered them."""

from copy import deepcopy
from dataclasses import dataclass

from sqlalchemy import select

from openagents.core.onm_events import Event

from app.business.direct_messages import NO_RESPONSE, dm_session_id
from app.models import ApprovalRequest, WorkspaceMember
from app.services.approval_cards import linked_task, request_text, serialize
from app.services.notify import REASON_APPROVAL, notify


KIND = "service_request"
THREAD_KIND = "thread_agent_request"
ISSUE_KIND = "issue_agent_request"


@dataclass(frozen=True)
class RequestReviewer:
    agent_name: str
    display_name: str | None
    email: str
    kind: str = KIND


def request_targets(event):
    if event.type != "workspace.message.posted" or (event.payload or {}).get("message_type", "chat") != "chat":
        return []
    targets = list((event.metadata or {}).get("target_agents") or [])
    return [] if targets == [NO_RESPONSE] else targets


def request_members(db, workspace, targets):
    return db.execute(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == workspace.id,
        WorkspaceMember.agent_name.in_(targets),
        WorkspaceMember.status != "removed",
    )).scalars().all()


async def gate_direct_requests(event, db, workspace, post_card, *, after_commit):
    targets = request_targets(event)
    if not targets:
        return event
    reviewers = [RequestReviewer(member.agent_name, member.display_name, member.request_approver_email)
                 for member in request_members(db, workspace, targets) if member.request_approver_email]
    return await stage_requests(event, db, workspace, targets, reviewers, post_card, after_commit=after_commit)


async def stage_requests(event, db, workspace, targets, reviewers, post_card, *, after_commit=None):
    event.metadata["target_agents"] = targets or [NO_RESPONSE]
    if not reviewers:
        return event
    channel = event.target[8:] if event.target.startswith("channel/") else dm_session_id(event.source, event.target)
    snapshot = {"source": event.source, "target": event.target, "payload": deepcopy(event.payload),
                "metadata": deepcopy(event.metadata), "visibility": getattr(event.visibility, "value", event.visibility)}
    for member in reviewers:
        reviewer = member.email
        request = ApprovalRequest(workspace_id=str(workspace.id), channel_name=channel,
            requested_by=member.agent_name, kind=member.kind, action=f"Start a task with {member.display_name or member.agent_name}",
            details=(event.payload or {}).get("content", ""), required_role="any", assignee_email=reviewer,
            status="pending", policy_requirements={"members": [reviewer], "approved_by": [],
                "role_required": None, "role_approved": False, "service_trigger": snapshot,
                "trigger_event_id": event.id, "agent_owner": reviewer if member.kind in (THREAD_KIND, ISSUE_KIND) else None})
        db.add(request)
        db.flush()
        card = Event(type="workspace.message.posted", source=event.source, target=event.target, visibility=event.visibility,
            payload={"content": request_text(request), "message_type": "approval", "approval": serialize(request)},
            metadata={"approval_id": request.id, "target_agents": [NO_RESPONSE]})
        request.request_event_id = card.id
        await post_card(card)
        task = linked_task(db, str(workspace.id), channel)
        if task is not None:
            task.status = "need_input"
        notify(db, str(workspace.id), source="system:approval", title=request.action,
            message=f"Approval from {reviewer} is required before {member.display_name or member.agent_name} starts this request.",
            priority="high", channel_name=channel, reason=REASON_APPROVAL,
            recipient_email=reviewer, kind="approval", action_ref=request.id, after_commit=after_commit)
        targets = [target for target in targets if target != member.agent_name]
    event.metadata["target_agents"] = targets or [NO_RESPONSE]
    return event
