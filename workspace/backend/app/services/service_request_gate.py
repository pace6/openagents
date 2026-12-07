"""Stage service-request approvals with the message that triggered them."""

from copy import deepcopy

from sqlalchemy import select

from openagents.core.onm_events import Event

from app.business.direct_messages import NO_RESPONSE, dm_session_id
from app.business.approval_cards import request_text, serialize
from app.business.approvals import HeldApprovalStaging, held_approval_draft
from app.business.notifications import NotificationDraft, NotificationStaging
from app.business.room_approval import ISSUE_KIND, KIND, THREAD_KIND, RequestReviewer, request_targets
from app.models import WorkspaceMember
from app.services.approval_cards import linked_task
from app.services.notify import REASON_APPROVAL


def request_members(db, workspace, targets):
    return db.execute(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == workspace.id,
        WorkspaceMember.agent_name.in_(targets),
        WorkspaceMember.status != "removed",
    )).scalars().all()


async def gate_direct_requests(event, db, workspace, post_card, *, approvals: HeldApprovalStaging,
                               notifications: NotificationStaging, after_commit):
    targets = request_targets(event)
    if not targets:
        return event
    reviewers = [RequestReviewer(member.agent_name, member.display_name, member.request_approver_email)
                 for member in request_members(db, workspace, targets) if member.request_approver_email]
    return await stage_requests(event, db, workspace, targets, reviewers, post_card, approvals=approvals,
                                notifications=notifications, after_commit=after_commit)


async def stage_requests(event, db, workspace, targets, reviewers, post_card, *,
                         approvals: HeldApprovalStaging, notifications: NotificationStaging, after_commit=None):
    event.metadata["target_agents"] = targets or [NO_RESPONSE]
    if not reviewers:
        return event
    channel = event.target[8:] if event.target.startswith("channel/") else dm_session_id(event.source, event.target)
    snapshot = {"source": event.source, "target": event.target, "payload": deepcopy(event.payload),
                "metadata": deepcopy(event.metadata), "visibility": getattr(event.visibility, "value", event.visibility)}
    for member in reviewers:
        reviewer = member.email
        wid = str(workspace.id)
        request = approvals.create_held(wid, held_approval_draft(
            channel, member, (event.payload or {}).get("content", ""), event.id, snapshot,
        ))
        card = Event(type="workspace.message.posted", source=event.source, target=event.target, visibility=event.visibility,
            payload={"content": request_text(request), "message_type": "approval", "approval": serialize(request)},
            metadata={"approval_id": request.id, "target_agents": [NO_RESPONSE]})
        approvals.update(request, {"request_event_id": card.id})
        await post_card(card)
        task = linked_task(db, str(workspace.id), channel)
        if task is not None:
            task.status = "need_input"
        notifications.notify(wid, NotificationDraft(
            "system:approval", request.action,
            f"Approval from {reviewer} is required before {member.display_name or member.agent_name} starts this request.",
            priority="high", channel_name=channel, reason=REASON_APPROVAL,
            recipient_email=reviewer, kind="approval", action_ref=request.id,
        ), after_commit=after_commit)
        targets = [target for target in targets if target != member.agent_name]
    event.metadata["target_agents"] = targets or [NO_RESPONSE]
    return event
