"""Hold routed service requests until the configured person approves them."""
from copy import deepcopy

from sqlalchemy import select
from openagents.core.onm_events import Event
from openagents.core.onm_mods import PipelineContext
from app.business.room_approval import ApprovalCandidate, RoomApprovalFacts, plan_approval
from app.models import WorkspaceMember, Channel, AgentService
from app.services import approvals
from app.services.service_request_gate import (
    ISSUE_KIND, KIND, THREAD_KIND, RequestReviewer, request_members, request_targets, stage_requests,
)


def room_approval_facts(event, db, workspace, targets, bearer):
    channel_row = None
    if event.target.startswith("channel/"):
        channel_row = db.execute(select(Channel).where(Channel.workspace_id == workspace.id, Channel.name == event.target[8:])).scalar_one_or_none()
    if channel_row and channel_row.service_id:
        service = db.get(AgentService, channel_row.service_id)
        reviewer = None
        if service and service.request_approver_email:
            reviewer = RequestReviewer(service.agent_name, service.name, service.request_approver_email)
        return RoomApprovalFacts(service_room=True, service_reviewer=reviewer)

    from app.services.thread_agent_requests import issue_for_work, request_access
    from app.services.message_identity import human_sender_email

    email = human_sender_email(event.payload or {}, event.metadata)
    check_access = channel_row is not None and event.source.startswith("human:") and (email or bearer)
    candidates = tuple(ApprovalCandidate(
        member.agent_name, member.display_name, member.request_approver_email, member.owner_email,
        request_access(db, workspace.id, channel_row, member, email) if check_access else None,
    ) for member in request_members(db, workspace, targets))
    issue_work = any(candidate.access == "approval" for candidate in candidates) and issue_for_work(db, channel_row) is not None
    return RoomApprovalFacts(issue_work=issue_work, candidates=candidates)


def post_denial_notices(event, db, workspace, denied):
    from app.services.thread_agent_requests import blocked_notice

    channel = db.execute(select(Channel).where(
        Channel.workspace_id == workspace.id, Channel.name == event.target.removeprefix("channel/"),
    )).scalar_one()
    for name in denied:
        member = db.get(WorkspaceMember, (str(workspace.id), name))
        blocked_notice(db, workspace, channel, member, message_id=event.id)


async def gate_requests(event, context, *, stage_card=None, after_commit=None):
    targets = request_targets(event)
    if not targets:
        return event
    db, workspace = context.extra["db"], context.extra["workspace"]
    approval = plan_approval(event, targets, room_approval_facts(event, db, workspace, targets, context.extra.get("bearer_token")))
    if approval.denied:
        post_denial_notices(event, db, workspace, approval.denied)

    async def post_card(card):
        from app.pipeline_factory import pipeline

        card_context = PipelineContext(network_id=str(workspace.id), agent_address=card.source,
            db=db, workspace=workspace, token=workspace.password_hash,
            append_message=context.extra.get("append_message"))
        await pipeline.process(card, card_context)

    return await stage_requests(event, db, workspace, list(approval.targets), approval.reviewers, stage_card or post_card,
                                after_commit=after_commit)


def release_request(db, workspace, approval, actor_label):
    """Called only after the locked request passes its reviewer checks."""
    import asyncio
    from app.pipeline_factory import pipeline
    original = approval.policy_requirements["service_trigger"]
    accepted = approval.status == approvals.STATUS_APPROVED
    channel_row = db.execute(select(Channel).where(Channel.workspace_id == workspace.id, Channel.name == approval.channel_name)).scalar_one_or_none()
    if accepted and approval.kind in (THREAD_KIND, ISSUE_KIND):
        from app.services.thread_agent_requests import request_access
        from app.services.access_model import channel_participant_emails
        from app.models import ChannelMember
        from fastapi import HTTPException
        member = db.get(WorkspaceMember, (str(workspace.id), approval.requested_by))
        email = (original.get("payload") or {}).get("sender_email")
        owner = approval.policy_requirements.get("agent_owner")
        from app.services.thread_agent_requests import issue_for_work
        people = channel_participant_emails(db, channel_row) if channel_row else set()
        issue = issue_for_work(db, channel_row)
        if approval.kind == ISSUE_KIND:
            from app.routers.issues import _participants, _linked_channels
            people = {p["source"].removeprefix("human:") for p in _participants(db, issue, _linked_channels(db, issue)) if p["source"].startswith("human:")} if issue else set()
        if (not channel_row or not member or member.owner_email != owner
                or email not in people
                or owner not in people
                or not db.get(ChannelMember, (channel_row.id, member.agent_name))
                or request_access(db, workspace.id, channel_row, member, email) == "no"):
            raise HTTPException(403, "Agent sharing changed; this request can no longer start.")
    if accepted and channel_row and channel_row.service_id:
        from app.services.access_model import can_use_service
        from app.services.visibility import Viewer
        service = db.get(AgentService, channel_row.service_id)
        email = (original.get("payload") or {}).get("sender_email")
        if not service or not can_use_service(db, str(workspace.id), Viewer(False, email), service):
            from fastapi import HTTPException
            raise HTTPException(403, "Service access was revoked; request cannot start")
    payload = deepcopy(original["payload"]) if accepted else {}
    payload.update({"message_type": "chat" if accepted else "approval", "approval": approvals.serialize(approval)})
    payload["content"] = (f"Approved by {actor_label}. Task request:\n{payload.get('content', '')}"
                          if accepted else f"Task request rejected by {actor_label}.")
    event = Event(type="workspace.message.posted", source=original["source"], target=original["target"], visibility=original.get("visibility") or "channel",
        payload=payload, metadata={**original.get("metadata", {}), "approval_id": approval.id,
            "target_agents": [approval.requested_by] if accepted else ["__no_response__"]})
    approval.resolution_event_id = event.id
    context = PipelineContext(network_id=str(workspace.id), agent_address=event.source, db=db,
        workspace=workspace, token=workspace.password_hash,
        approved_service_agent=approval.requested_by if accepted else None)
    asyncio.run(pipeline.process(event, context))
    task = approvals._linked_task(db, str(workspace.id), approval.channel_name)
    if accepted and task is not None and task.status == "need_input":
        task.status = "in_progress"
    db.flush()
