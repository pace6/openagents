"""Read room routing facts, then stage the chosen changes with the post."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial

from sqlalchemy import select

from openagents.core.onm_mods import EventRejected
from app.business.approvals import HeldApprovalStaging
from app.business.notifications import NotificationStaging

from app.event_context import EventContext

from app.business.conversations import AsyncEffect, Message
from app.business.direct_messages import NO_RESPONSE, is_failure_report
from app.business.network_events import agent_work_stopped
from app.business.room_messages import RoomFollowUps, RoomNotice, RoomNoticeStore, RoomWriteState
from app.business.room_post_rules import (
    ActiveRoomWorkflow, PostingRoom, RoomAgent, RoomPostingIdentity,
)
from app.config import config
from app.infrastructure.postgres.conversations import _scope_state, open_read_scope
from app.infrastructure.postgres.task_progress import read_task_progress
from app.infrastructure.postgres.request_rights import room_request_access
from app.infrastructure.postgres.access import PostgresSharedEventAccess
from app.infrastructure.postgres.held_work import PostgresHeldTasks, post_denial_notices, prepare_sharing_message, room_approval_facts
from app.business.sharing import stage_held_work
from app.models import AgentService, Channel, ChannelMember, KanbanTask, User, Workspace, WorkspaceMember
from app.services.kanban_progress import next_task_position
from app.services.room_membership import join_channel_as_human
from app.services.room_notices import blocked_notice_text
from app.infrastructure.postgres.stop_history import PostgresStopHistory
from app.services.workspace_people import upsert_human_collaborator
from app.infrastructure.postgres.access_resources import can_use_service, resolve_principal
from app.services.agent_sessions import validate_session
from app.business.post_audience import PostAudiencePort
from app.services.event_delivery import event_payload, publish_event_snapshot, publish_notices
from app.services.guest_identity import is_guest_agent, is_guest_source
from app.services.message_identity import human_sender_email
from app.infrastructure.postgres.access_resources import can_view_channel, hidden_agent_names
from app.services.visibility import Viewer


@dataclass(frozen=True)
class RoomEntry:
    token: str | None = None
    bearer: str | None = None
    runtime_sender: str | None = None
    defer_routing: bool = False
    route_explicit_mentions: bool = False
    collect_notices: bool = False


_entry: ContextVar[RoomEntry] = ContextVar("room_post_entry")


@contextmanager
def open_room_post_scope(db, workspace_id, *, schedule=None, parent_owns_commit=False, **entry_fields):
    entry = RoomEntry(**entry_fields)
    token = _entry.set(entry)
    try:
        with open_read_scope(db, workspace_id, schedule=schedule, runtime_sender=entry.runtime_sender,
                             parent_owns_commit=parent_owns_commit):
            yield
    finally:
        _entry.reset(token)


def _database():
    store = _scope_state.get().store
    return store.db, store.db.get(Workspace, store.workspace_id)


def _room_row(name, *, lock=False):
    store = _scope_state.get().store
    query = select(Channel).where(Channel.workspace_id == store.workspace_id, Channel.name == name)
    if lock:
        # Serialize room updates without blocking the FK check of a membership insert.
        query = query.with_for_update(key_share=True).execution_options(populate_existing=True)
    return store.db.scalar(query)


def _members():
    store = _scope_state.get().store
    return tuple(store.db.scalars(select(WorkspaceMember).where(WorkspaceMember.workspace_id == store.workspace_id)))


class PostgresRoomPosting:
    def __init__(self, follow_ups: RoomFollowUps, approvals: HeldApprovalStaging,
                 notifications: NotificationStaging, notices: RoomNoticeStore, audience: PostAudiencePort):
        self.follow_ups = follow_ups
        self.approvals = approvals
        self.notifications = notifications
        self.notices = notices
        self.audience = audience

    def session_revoked(self, message):
        if not message.source.startswith("openagents:"):
            return False
        db, workspace = _database()
        return validate_session(db, workspace.id, message.source.removeprefix("openagents:"),
                                (message.metadata or {}).get("session_id")) == "session_revoked"

    def allow_stale_session(self, message):
        return _scope_state.get().parent_owns_commit or _entry.get().runtime_sender == message.source

    def reply_requester(self, message):
        from app.services.thread_activity import reply_requester

        db, workspace = _database()
        return reply_requester(db, str(workspace.id), message.source, message.target, message.metadata)

    def guest_agent(self, source):
        db, workspace = _database()
        return is_guest_agent(db.get(WorkspaceMember, (str(workspace.id), source.removeprefix("openagents:"))))

    def guest_person(self, source):
        return is_guest_source(source)

    def failure_report(self, message):
        return is_failure_report(message)

    def identity(self, message):
        entry = _entry.get()
        email = human_sender_email(message.payload, message.metadata) if message.source.startswith("human:") else None
        name = ""
        if email:
            db, _ = _database()
            name = (db.scalar(select(User.display_name).where(User.email == email)) or "").strip()
        return RoomPostingIdentity(email, name, is_guest_source(message.source), bool(email or entry.bearer),
                                   entry.defer_routing, entry.route_explicit_mentions)

    def room(self, message):
        from app.services.personal_assistant import is_personal_channel

        name = message.target.removeprefix("channel/")
        channel = _room_row(name)
        if channel is None:
            return None
        db, _ = _database()
        participants = tuple(RoomAgent(row.agent_name, None, None) for row in channel.participants or ())
        return PostingRoom(str(channel.id), name, channel.status, channel.title, channel.title_manually_set,
            channel.visibility, channel.owner_email, channel.director_email, channel.master_agent,
            channel.response_mode, channel.orchestration_mode, channel.orchestration_instruction,
            channel.service_id, participants, is_personal_channel(db, channel))

    def agents(self):
        return tuple(RoomAgent(row.agent_name, row.display_name, row.agent_type) for row in _members())

    def check_private_room(self, message, room, email):
        db, workspace = _database()
        if not can_view_channel(db, str(workspace.id), Viewer(False, email), _room_row(room.name)):
            raise EventRejected("workspace_mod", "private_thread")

    def attach_reply(self, message, room):
        from app.services.message_replies import attach_reply

        db, workspace = _database()
        attach_reply(message, db, workspace, room)

    def service_target(self, message, room, email):
        db, workspace = _database()
        entry = _entry.get()
        principal = resolve_principal(db, workspace, entry.token, f"Bearer {entry.bearer}" if entry.bearer else None)
        viewer = Viewer(False, email) if principal.machine else principal
        if viewer.email:
            message.payload["sender_email"] = viewer.email
        service = db.get(AgentService, room.service_id)
        if not service or not can_use_service(db, str(workspace.id), viewer, service):
            raise EventRejected("workspace_mod", "service_access_denied")
        return service.agent_name

    def hidden_agents(self, email):
        db, workspace = _database()
        return hidden_agent_names(db, str(workspace.id), Viewer(False, email), _members())

    def request_modes(self, room, email):
        db, workspace = _database()
        members = _members()
        channel = _room_row(room.name)
        return {member.agent_name: room_request_access(db, workspace.id, channel, member, email) for member in members}

    def blocked_notice(self, room, agent):
        db, workspace = _database()
        member = db.get(WorkspaceMember, (str(workspace.id), agent))
        return RoomNotice(blocked_notice_text(db, workspace, _room_row(room.name), member), "agent_access_required")

    def workflow(self, room):
        from app.services.personal_assistant import is_yumi
        from app.services.workflow import get_active_run

        db, workspace = _database()
        run = get_active_run(db, str(workspace.id), room.name)
        if run is None:
            return None
        step = next((s for s in (run.snapshot or {}).get("steps", []) if s.get("id") == run.current_step), None)
        assignee = (step or {}).get("assignee") or {}
        agent = assignee.get("agent") if assignee.get("kind") == "agent" else None
        return ActiveRoomWorkflow(None if is_yumi(db, workspace.id, agent) else agent)

    def stopped(self, room):
        return agent_work_stopped(PostgresStopHistory(_scope_state.get().store), room.name)

    def review_handoff(self, message, room):
        from app.services.review_handoff import reviewer_targets

        db, workspace = _database()
        return reviewer_targets(db, workspace, _room_row(room.name), message,
                                request_right=lambda channel, agent, email:
                                room_request_access(db, workspace.id, channel, agent, email))

    def completion_enabled(self):
        return config.COMPLETION_ROUTING_ENABLED

    def lock_room(self, message):
        room = _room_row(message.target.removeprefix("channel/"), lock=True)
        return RoomWriteState(room.status, room.title, room.title_manually_set) if room else None

    def stage(self, message, changes):
        if not message.target.startswith("channel/"):
            return
        db, workspace = _database()
        room = _room_row(message.target.removeprefix("channel/"))
        if room is not None:
            if changes.unarchive:
                room.status = "active"
            for notice in changes.notices:
                self.notices.stage_notice(room.name, notice, trigger_id=message.id)
            if changes.title is not None:
                room.title = changes.title
                # The room's folder in Files is its title (pixel-team #151).
                from app.infrastructure.postgres.file_bridges import follow_room_folder
                db.flush()
                follow_room_folder(db, str(workspace.id), room.name)
            if changes.posting_person:
                upsert_human_collaborator(workspace, message.payload, db, message.metadata)
                join_channel_as_human(room, message.payload, db, message.metadata)
            members = {row.agent_name for row in room.participants or ()}
            if changes.drop_no_response_member and NO_RESPONSE in members:
                old = db.get(ChannelMember, (room.id, NO_RESPONSE))
                if old:
                    db.delete(old)
            for agent in dict.fromkeys(changes.agents_to_join):
                if agent != NO_RESPONSE and agent not in members:
                    db.add(ChannelMember(channel_id=room.id, agent_name=agent))
            db.flush()

    def task_state(self, message):
        db, workspace = _database()
        return read_task_progress(db, workspace, message.target.removeprefix("channel/"))

    def resume_task(self, task):
        db, workspace = _database()
        row = db.get(KanbanTask, task.id)
        row.status = "in_progress"
        row.position = next_task_position(db, workspace, "in_progress")

    def approval_facts(self, message, targets):
        db, workspace = _database()
        return room_approval_facts(message, db, workspace, targets, _entry.get().bearer)

    async def stage_approval(self, message, approval, append, after_commit):
        db, workspace = _database()

        async def stage_card(card):
            if not PostgresSharedEventAccess(db).event_write_allowed(workspace):
                raise EventRejected("auth", "rejected by guard")
            append(card)

        if approval.denied:
            post_denial_notices(message, db, workspace, approval.denied)
        await stage_held_work(message, workspace, list(approval.targets), approval.reviewers, stage_card,
                              messages=prepare_sharing_message, tasks=PostgresHeldTasks(db),
                              approvals=self.approvals, notifications=self.notifications, after_commit=after_commit)

    def stamp_instructions(self, message):
        from app.services.thread_collaboration import apply_instructions

        db, workspace = _database()
        context = EventContext(network_id=str(workspace.id), agent_address=message.source, db=db, workspace=workspace)
        apply_instructions(message, context)

    def after_save(self, posted, plan):
        message = posted.message
        workspace_id, snapshot = message.network_id, event_payload(message)
        if _scope_state.get().parent_owns_commit:
            effects = []
            if posted.notices and not _entry.get().collect_notices:
                effects.append(partial(publish_notices, workspace_id, posted.notices))
            if plan.classify_task and message.source.startswith("openagents:"):
                effects.append(AsyncEffect(partial(self.follow_ups.classify_task_post, message)))
            if plan.route_completion:
                effects.append(AsyncEffect(partial(self.follow_ups.complete_room, message)))
            return tuple(effects)
        tell = partial(self.audience.tell, message)
        if _entry.get().runtime_sender == message.source:
            return (tell, partial(publish_event_snapshot, workspace_id, snapshot, posted.notices, invalidate=False))
        return (tell, partial(publish_event_snapshot, workspace_id, snapshot, posted.notices))
