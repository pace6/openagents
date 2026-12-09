"""Storage and Room staging for the Issues discussion ports."""

import asyncio
from dataclasses import asdict
from uuid import uuid4

from openagents.core.onm_events import Event
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.infrastructure.postgres.access import PostgresSharedEventAccess
from app.business.issue_discussion import (
    FileView, IssueCopyCollision, KnowledgeView, ParticipantFact, RequestRight,
)
from app.business.files import reader_of
from app.business.issues import IssueAuthor
from app.business.knowledge import KnowledgePort
from app.business.room_messages import RoomAddress, RoomMessageStaging, RoomPostMessage
from app.business.room_routing import HumanMentionRule
from app.business.rooms import RoomLifecycleEvent, RoomLifecycleKind, RoomLifecyclePort
from app.infrastructure.issue_discussion import comment_data, discussion_entries
from app.infrastructure.issue_signals import append_issue_comment
from app.infrastructure.postgres.conversations import PostgresUnitOfWork, _scope_state
from app.models import (
    Channel, FileRecord, Issue, IssueAgentSharing, IssueComment, IssueThread, KanbanTask,
    User, Workspace, WorkspaceMember, WorkspaceMembership,
)
from app.infrastructure.postgres.access_resources import (
    Principal,
    explain,
    resource_for_agent,
    resource_for_channel,
)
from app.services.event_store import (
    Channels, ChatKind, EventMatch, LatestMessage, ReceiptId, StartsWith,
)
from app.services.personal_assistant import is_yumi
from app.infrastructure.postgres.access_resources import can_view_channel_name


def _store():
    return _scope_state.get().store


def _principal(reader, workspace):
    return Principal(reader.kind, email=reader.email, role=reader.role, agent_name=reader.agent_name,
                     owner_email=reader.owner_email, workspace_id=workspace)


def _file(row):
    return FileView(row.id, row.filename, row.content_type, row.size)


def _knowledge(row):
    return KnowledgeView(row.id, row.title, row.slug)


def _active_resources(store, model, ids):
    if not ids:
        return []
    return list(store.db.scalars(select(model).where(
        model.workspace_id == store.workspace_id, model.id.in_(ids), model.status == "active",
    )))


class PostgresIssueDiscussionWork(PostgresUnitOfWork):
    def commit_copy(self):
        try:
            self.commit()
        except IntegrityError as exc:
            raise IssueCopyCollision() from exc


class PostgresIssueDiscussionStore:
    def room(self, name):
        store = _store()
        return store.db.scalar(select(Channel).where(
            Channel.workspace_id == store.workspace_id, Channel.name == name, Channel.status != "deleted",
        ))

    def authors(self, issue):
        return [IssueAuthor(row.author, row.author_name or "") for row in _store().db.scalars(
            select(IssueComment).where(IssueComment.issue_id == issue.id)
        )]

    def event(self, event_id):
        return _store().get_events(ReceiptId(event_id)).get(event_id)

    def copied(self, issue_key, event_id):
        row = _store().db.execute(select(IssueComment).where(
            IssueComment.issue_id == issue_key, IssueComment.source_event_id == event_id,
        )).scalar_one_or_none()
        return comment_data(row) if row is not None else None

    def append(self, issue, author, text, file_ids, source_event_id):
        comment = append_issue_comment(_store().db, issue, author.source, text,
                                       "result" if source_event_id else "comment", source_event_id,
                                       author_name=author.name)
        comment.file_ids = file_ids
        return comment

    def comment_receipt(self, comment):
        return comment_data(comment)

    def discussion(self, issue, rooms, limit=None):
        return discussion_entries(_store().db, issue, rooms, limit)

    def latest(self, rooms):
        names = {room.name for room in rooms}
        if not names:
            return {}
        rows = _store().read_latest_by_room(
            Channels(tuple(names)), LatestMessage(EventMatch(source=StartsWith("openagents:"),
                                                             chat=ChatKind.INCLUDING_MISSING)),
        )
        return {event.target.removeprefix("channel/"): {
            "id": event.id, "author": event.source, "content": (event.payload or {}).get("content", ""),
        } for event in rows}

    def sharing(self, issue, person_email):
        row = _store().db.get(IssueAgentSharing, (issue.id, person_email))
        return row.mode if row else "no"

    def save_sharing(self, issue, person_email, mode):
        db = _store().db
        row = db.get(IssueAgentSharing, (issue.id, person_email))
        if row is None:
            row = IssueAgentSharing(issue_id=issue.id, owner_email=person_email)
            db.add(row)
        row.mode = mode

    def issued_shares(self):
        store = _store()
        rows = store.db.execute(select(IssueAgentSharing, Issue).join(Issue, Issue.id == IssueAgentSharing.issue_id)
            .where(Issue.workspace_id == store.workspace_id, IssueAgentSharing.mode.in_(["yes", "approval"])))
        return [(row.owner_email, issue) for row, issue in rows]

    def active_agents(self):
        store = _store()
        return list(store.db.scalars(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == store.workspace_id, WorkspaceMember.status != "removed",
        )))

    def issue_for_room(self, room, *, task_room):
        store = _store()
        if task_room:
            return store.db.scalars(select(Issue).join(KanbanTask, KanbanTask.issue_id == Issue.id).where(
                KanbanTask.channel_name == room.name, KanbanTask.workspace_id == store.workspace_id,
                Issue.workspace_id == store.workspace_id,
            )).first()
        return store.db.scalars(select(Issue).join(IssueThread, IssueThread.issue_id == Issue.id).where(
            IssueThread.channel_id == room.id, Issue.workspace_id == store.workspace_id,
        )).first()

    def stage_task_work_link(self, issue_id, room_name):
        store = _store()
        issue = self.issue_by_id(issue_id)
        room = store.db.execute(select(Channel).where(Channel.name == room_name,
            Channel.workspace_id == store.workspace_id)).scalar_one_or_none()
        if issue and room and not store.db.get(IssueThread, (issue.id, room.id)):
            store.db.add(IssueThread(issue_id=issue.id, channel_id=room.id))

    def issue_by_id(self, issue_id):
        store = _store()
        issue = store.db.get(Issue, issue_id) if issue_id else None
        return issue if issue and str(issue.workspace_id) == store.workspace_id else None

    def task_context(self, issue_id):
        store = _store()
        issue = store.db.execute(select(Issue).where(Issue.id == issue_id,
            Issue.workspace_id == store.workspace_id)).scalar_one_or_none()
        if issue is None:
            return None, []
        comments = store.db.scalars(select(IssueComment).where(IssueComment.issue_id == issue.id,
            IssueComment.kind != "status").order_by(IssueComment.created_at.desc()).limit(10))
        return issue, [(comment.author, comment.content) for comment in comments]

    def ordered_files(self, ids):
        rows = {row.id: _file(row) for row in _active_resources(_store(), FileRecord, ids)}
        return [rows[id_] for id_ in ids if id_ in rows]


class PostgresIssueDiscussion(PostgresIssueDiscussionStore):
    def __init__(self, knowledge: KnowledgePort):
        self.knowledge = knowledge

    def knowledge_references(self, ids):
        return [_knowledge(entry) for entry in self.knowledge.active_references(ids)]


class PostgresIssueRequestAccess:
    def can_request(self, agent, email):
        store = _store()
        personal = is_yumi(store.db, store.workspace_id, agent.agent_name)
        grant = bool(not personal and agent.status != "removed" and email and explain(
            store.db, Principal("human", email=email, workspace_id=store.workspace_id), resource_for_agent(agent),
            "act", store.workspace_id, include_thread_sharing=False,
        ).allowed)
        return RequestRight(personal, grant)


class PostgresIssueDiscussionAccess(PostgresIssueRequestAccess):
    def __init__(self, file_access):
        self.file_access = file_access

    def participant(self, kind, key):
        store = _store()
        if kind == "human":
            user = store.db.execute(select(User).join(WorkspaceMembership).where(
                WorkspaceMembership.workspace_id == store.workspace_id, func.lower(User.email) == key,
            )).scalar_one_or_none()
            return ParticipantFact(user.display_name) if user else None
        if is_yumi(store.db, store.workspace_id, key):
            return ParticipantFact(None, personal_assistant=True)
        member = store.db.get(WorkspaceMember, (store.workspace_id, key))
        return ParticipantFact(member.display_name, agent_status=member.status) if member else None

    def can_view_room(self, reader, name):
        store = _store()
        return can_view_channel_name(store.db, store.workspace_id, _principal(reader, store.workspace_id), name)

    def public_room(self, room):
        return resource_for_channel(room).visibility == "public"

    def owner_name(self, email):
        if email:
            user = _store().db.execute(select(User).where(User.email == email)).scalar_one_or_none()
            return user.display_name if user else None
        return None

    def file_facts(self, ids, reader):
        # Files answers who reads a file, with one held reader for the whole selection.
        held = self.file_access.hold(reader_of(reader.kind, email=reader.email, role=reader.role,
                                               agent_name=reader.agent_name, owner_email=reader.owner_email))
        return [(_file(row), self.file_access.readable(held, row))
                for row in _active_resources(_store(), FileRecord, ids)]


class PostgresIssueDiscussionFacts(PostgresIssueDiscussionAccess):
    def __init__(self, file_access, knowledge: KnowledgePort):
        super().__init__(file_access)
        self.knowledge = knowledge

    def knowledge_facts(self, ids, reader):
        viewer = reader_of(reader.kind, email=reader.email, role=reader.role, agent_name=reader.agent_name,
                           owner_email=reader.owner_email)
        return [(_knowledge(entry), readable) for entry, readable in self.knowledge.active_facts(ids, viewer)]


class PostgresIssueWorkRooms:
    def __init__(self, rooms: RoomLifecyclePort, posts: RoomMessageStaging, post_scope, schedule):
        self.rooms = rooms
        self.posts = posts
        self.post_scope = post_scope
        self.schedule = schedule

    def workspace_id(self):
        return _store().workspace_id

    def event_write_allowed(self):
        store = _store()
        workspace = store.db.get(Workspace, store.workspace_id)
        return PostgresSharedEventAccess(store.db).event_write_allowed(workspace)

    def stage_room(self, request):
        name = f"issue-work-{uuid4().hex[:12]}"
        source = request.author.source
        event = Event(type=RoomLifecycleKind.CREATE, source=source, target="core", payload={
            "name": name, "title": request.title, "participants": list(request.agents), "visibility": "public",
            **({"owner_email": source.removeprefix("human:")} if source.startswith("human:") and "@" in source else {}),
        })
        self.rooms.stage_create_room(RoomLifecycleEvent(event.id, self.workspace_id(), RoomLifecycleKind.CREATE,
            event.source, event.target, event.timestamp, event.payload, event.metadata,
            getattr(event.visibility, "value", event.visibility)))
        return name

    def stage_post(self, room, request, content, files):
        store = _store()
        workspace = store.db.get(Workspace, store.workspace_id)
        source = request.author.source
        event = Event(type="workspace.message.posted", source=source, target=f"channel/{room}", payload={
            "content": content, "message_type": "chat", "sender_name": request.author.name,
            "sender_email": source.removeprefix("human:") if "@" in source else None,
            **({"attachments": [asdict(file) for file in files]} if files else {}),
        }, metadata={"target_agents": list(request.agents)})
        message = RoomPostMessage(event.id, store.workspace_id, event.type, event.source, RoomAddress(event.target),
                                  event.timestamp, event.payload, event.metadata, event.visibility)
        with self.post_scope(store.db, store.workspace_id, parent_owns_commit=True, schedule=self.schedule,
                             token=workspace.password_hash, collect_notices=False):
            return asyncio.run(self.posts.stage_message(message, mention_rule=HumanMentionRule.LEADING_FIRST)).message
