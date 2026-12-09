"""Stage Sharing cards and held requests in the owner's existing transaction."""

import logging

from openagents.core.onm_events import Event
from openagents.core.onm_mods import EventRejected
from sqlalchemy import select

from app.business.conversations import ApprovedTarget, Message
from app.business.room_approval import ApprovalCandidate, RequestReviewer, RoomApprovalFacts, plan_approval, request_targets
from app.business.room_messages import RoomAddress, RoomPostMessage, WorkspaceAddress
from app.business.sharing import stage_held_work
from app.infrastructure.postgres.access import PostgresSharedEventAccess
from app.infrastructure.postgres.conversations import _scope_state, open_read_scope
from app.infrastructure.postgres.request_rights import PostgresIssueRequestFacts, room_request_access
from app.models import AgentService, Channel, ChannelMember, WorkspaceMember
from app.infrastructure.postgres.access_resources import can_use_service, channel_participant_emails
from app.services.approval_cards import linked_task
from app.services.message_identity import human_sender_email
from app.infrastructure.postgres.conversations import stage_quiet_room_notice
from app.services.room_notices import blocked_notice_text
from app.services.visibility import Viewer


logger = logging.getLogger("app.boundary.event_access")


def _db():
    return _scope_state.get().store.db


def _room(db, workspace, name):
    return db.execute(select(Channel).where(
        Channel.workspace_id == workspace, Channel.name == name,
    )).scalar_one_or_none()


class PostgresHeldReleaseFacts:
    def room(self, workspace, name):
        return _room(_db(), workspace, name)

    def agent(self, workspace, name):
        return _db().get(WorkspaceMember, (workspace, name))

    def release_people(self, room, issue_request):
        db = _db()
        people = channel_participant_emails(db, room) if room else set()
        issues = PostgresIssueRequestFacts(db, _scope_state.get().store.workspace_id)
        issue = issues.issue_for_work(room)
        return (issues.issue_people(issue) if issue else set()) if issue_request else people

    def attached(self, room, agent):
        return _db().get(ChannelMember, (room.id, agent.agent_name)) is not None

    def room_request_access(self, workspace, room, agent, person):
        return room_request_access(_db(), workspace, room, agent, person)

    def service_act(self, workspace, service, person):
        db = _db()
        row = db.get(AgentService, service)
        return bool(row and can_use_service(db, workspace, Viewer(False, person), row))


class PostgresHeldTasks:
    def __init__(self, db=None):
        self.db = db

    def linked_task(self, workspace, room):
        return linked_task(self.db if self.db is not None else _db(), workspace, room)

    def resume(self, task):
        task.status = "in_progress"

    def park(self, task):
        task.status = "need_input"


def prepare_sharing_message(workspace, draft):
    event = Event(type="workspace.message.posted", source=draft.source, target=draft.target,
                  payload=draft.payload, metadata=draft.metadata, visibility=draft.visibility)
    return Message(event.id, str(workspace.id), event.type, event.source, event.target,
                   event.timestamp, event.payload, event.metadata, event.visibility)


class PostgresSharingMessages:
    def __init__(self, rooms, direct, room_scope, schedule):
        self.rooms = rooms
        self.direct = direct
        self.room_scope = room_scope
        self.schedule = schedule

    def prepare(self, workspace, draft):
        return prepare_sharing_message(workspace, draft)

    async def stage(self, workspace, message, *, approved_agent=None, allow_refusal=False):
        try:
            await self._stage(workspace, message, approved_agent)
        except EventRejected:
            if not allow_refusal:
                raise
            return False
        return True

    def refused(self, workspace, *, allow_refusal):
        logger.warning("auth: rejected unauthorized/insufficient-role event for workspace %s", workspace.id)
        if not allow_refusal:
            raise EventRejected("auth", "rejected by guard")

    async def _stage(self, workspace, message, approved_agent):
        db = _db()
        token = workspace.password_hash

        approved = ApprovedTarget(approved_agent) if approved_agent else None
        if message.target.startswith(("human:", "openagents:")):
            with open_read_scope(db, message.network_id, parent_owns_commit=True, schedule=self.schedule):
                await self.direct.stage_message(message, approved=approved)
        else:
            address = RoomAddress(message.target) if message.target.startswith("channel/") else WorkspaceAddress(message.target)
            with self.room_scope(db, message.network_id, parent_owns_commit=True, schedule=self.schedule,
                                 token=token, bearer=None, collect_notices=False):
                await self.rooms.stage_message(RoomPostMessage(
                    message.id, message.network_id, message.type, message.source, address, message.timestamp,
                    message.payload, message.metadata, message.visibility,
                ), approved)


def request_members(db, workspace, targets):
    return db.execute(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == workspace.id, WorkspaceMember.agent_name.in_(targets),
        WorkspaceMember.status != "removed",
    )).scalars().all()


async def gate_direct_requests(event, db, workspace, post_card, *, approvals, notifications, after_commit):
    targets = request_targets(event)
    if not targets:
        return event
    reviewers = [RequestReviewer(member.agent_name, member.display_name, member.request_approver_email)
                 for member in request_members(db, workspace, targets) if member.request_approver_email]
    return await stage_held_work(event, workspace, targets, reviewers, post_card, messages=prepare_sharing_message,
                                 tasks=PostgresHeldTasks(db), approvals=approvals, notifications=notifications,
                                 after_commit=after_commit, direct_access=PostgresSharedEventAccess(db))


def room_approval_facts(event, db, workspace, targets, bearer):
    channel = _room(db, workspace.id, event.target[8:]) if event.target.startswith("channel/") else None
    if channel and channel.service_id:
        service = db.get(AgentService, channel.service_id)
        reviewer = None
        if service and service.request_approver_email:
            reviewer = RequestReviewer(service.agent_name, service.name, service.request_approver_email)
        return RoomApprovalFacts(service_room=True, service_reviewer=reviewer)

    email = human_sender_email(event.payload or {}, event.metadata)
    check_access = channel is not None and event.source.startswith("human:") and (email or bearer)
    candidates = tuple(ApprovalCandidate(
        member.agent_name, member.display_name, member.request_approver_email, member.owner_email,
        room_request_access(db, workspace.id, channel, member, email) if check_access else None,
    ) for member in request_members(db, workspace, targets))
    issue_work = (any(candidate.access == "approval" for candidate in candidates)
                  and PostgresIssueRequestFacts(db, workspace.id).issue_for_work(channel) is not None)
    return RoomApprovalFacts(issue_work=issue_work, candidates=candidates)


def post_denial_notices(event, db, workspace, denied):
    channel = db.execute(select(Channel).where(
        Channel.workspace_id == workspace.id, Channel.name == event.target.removeprefix("channel/"),
    )).scalar_one()
    for name in denied:
        member = db.get(WorkspaceMember, (str(workspace.id), name))
        stage_quiet_room_notice(db, workspace.id, f"channel/{channel.name}",
                                blocked_notice_text(db, workspace, channel, member), "agent_access_required",
                                message_id=event.id)


async def gate_requests(event, context, *, stage_card, approvals, notifications, after_commit=None):
    targets = request_targets(event)
    if not targets:
        return event
    db, workspace = context.extra["db"], context.extra["workspace"]
    approval = plan_approval(event, targets, room_approval_facts(event, db, workspace, targets, context.extra.get("bearer_token")))
    if approval.denied:
        post_denial_notices(event, db, workspace, approval.denied)
    return await stage_held_work(event, workspace, list(approval.targets), approval.reviewers, stage_card,
                                 messages=prepare_sharing_message, tasks=PostgresHeldTasks(db), approvals=approvals,
                                 notifications=notifications, after_commit=after_commit)
