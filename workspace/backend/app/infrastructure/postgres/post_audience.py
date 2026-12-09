"""PostgreSQL facts and writes for who is told about a posted message."""

import re
from datetime import timezone

from sqlalchemy import select

from app.business.conversations import Message
from app.business.post_audience import AudienceRoom, IssueRoom, LinkedIssue, UnreadDm
from app.infrastructure.postgres.conversations import _scope_state
from app.models import (
    Channel, ChannelHumanMember, Issue, IssueThread, NotificationRecord, User, Workspace, WorkspaceCollaborator,
    WorkspaceMember, WorkspaceMembership,
)


def person_keys(db, workspace_id: str) -> dict[str, str]:
    """Every handle a person can be @-named by → that person's email.

    Two kinds of key per person: the email's local part, and the display
    name's slug plus its first word. Members (users) come first, then legacy
    collaborator rows, so a collaborator's roster name wins a collision.
    """
    rows = list(db.execute(
        select(User.email, User.display_name)
        .join(WorkspaceMembership, WorkspaceMembership.user_id == User.id)
        .where(WorkspaceMembership.workspace_id == workspace_id)
    ).all())
    rows += list(db.execute(
        select(WorkspaceCollaborator.email, WorkspaceCollaborator.display_name)
        .where(WorkspaceCollaborator.workspace_id == workspace_id)
    ).all())
    keys: dict[str, str] = {}
    for email, display_name in rows:
        if not email:
            continue
        email = email.strip().lower()
        local = email.split("@", 1)[0]
        if local:
            keys[local] = email
        cleaned = (display_name or "").strip().lower()
        if cleaned:
            slug = re.sub(r"[^a-z0-9]+", "-", cleaned).strip("-")
            if slug:
                keys[slug] = email
            first = cleaned.split()[0]
            if first:
                keys[first] = email
    return keys


def display_name(db, workspace_id: str, email: str) -> str | None:
    row = db.execute(select(WorkspaceCollaborator.display_name).where(
        WorkspaceCollaborator.workspace_id == workspace_id, WorkspaceCollaborator.email == email,
    )).first()
    if row and row[0]:
        return row[0]
    row = db.execute(select(User.display_name).where(User.email == email)).first()
    return row[0] if row and row[0] else None


def is_member(db, workspace, email: str) -> bool:
    from app.services.access_model import role_for_email

    return workspace is not None and role_for_email(db, workspace, email) is not None


def _person(db, workspace, email):
    from app.services.access_model import Principal, role_for_email

    role = role_for_email(db, workspace, email)
    return Principal("human", email=email, role=role, workspace_id=str(workspace.id)) if role else None


class PostgresPostAudienceFacts:
    def _db(self):
        store = _scope_state.get().store
        return store.db, store.workspace_id

    def _workspace(self):
        db, workspace_id = self._db()
        return db.get(Workspace, workspace_id)

    def person_keys(self):
        return person_keys(*self._db())

    def agent_names(self):
        db, workspace_id = self._db()
        return frozenset(db.execute(
            select(WorkspaceMember.agent_name).where(WorkspaceMember.workspace_id == workspace_id)
        ).scalars())

    def display_name(self, email):
        return display_name(*self._db(), email)

    def is_member(self, email):
        db, _ = self._db()
        return is_member(db, self._workspace(), email)

    def can_view(self, email, room):
        from app.services.access_model import Principal, role_for_email
        from app.services.visibility import can_view_channel_name

        db, workspace_id = self._db()
        workspace = self._workspace()
        viewer = Principal("human", email=email, role=role_for_email(db, workspace, email), workspace_id=workspace_id)
        return can_view_channel_name(db, workspace_id, viewer, room)

    def room(self, name):
        db, workspace_id = self._db()
        channel = db.execute(
            select(Channel).where(Channel.workspace_id == workspace_id, Channel.name == name)
        ).scalar_one_or_none()
        return AudienceRoom(channel.title) if channel is not None else None

    def joined_people(self, room):
        db, workspace_id = self._db()
        return tuple(db.execute(
            select(ChannelHumanMember.user_email)
            .join(Channel, Channel.id == ChannelHumanMember.channel_id)
            .where(Channel.workspace_id == workspace_id, Channel.name == room)
        ).scalars())

    def unread_dm(self, recipient, sender):
        db, workspace_id = self._db()
        latest = db.execute(
            select(NotificationRecord)
            .where(
                NotificationRecord.workspace_id == workspace_id,
                NotificationRecord.kind == "dm",
                NotificationRecord.recipient_email == recipient,
                NotificationRecord.created_by == sender,
                NotificationRecord.is_read.is_(False),
                NotificationRecord.status == "active",
            )
            .order_by(NotificationRecord.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if latest is None or latest.created_at is None:
            return None
        created = latest.created_at if latest.created_at.tzinfo else latest.created_at.replace(tzinfo=timezone.utc)
        return UnreadDm(latest.id, created)

    def persisted_post(self, message_id):
        from app.services.event_store import EventStore, RawEventIds, RowConsistency, Service

        db, workspace_id = self._db()
        record = EventStore(db, workspace_id, Service()).get_events(
            RawEventIds((message_id,)), RowConsistency.FOR_UPDATE,
        ).get(message_id)
        if record is None:
            return None
        return Message(record.id, workspace_id, record.type, record.source, record.target, record.timestamp,
                       record.payload, record.metadata_, getattr(record, "visibility", None))

    def _issue_channel(self, name):
        db, workspace_id = self._db()
        return db.scalar(select(Channel).where(
            Channel.workspace_id == workspace_id, Channel.name == name, Channel.status != "deleted",
        ))

    def issue_room(self, room):
        db, workspace_id = self._db()
        channel = self._issue_channel(room)
        if channel is None:
            return None
        issues = db.scalars(select(Issue).join(IssueThread, IssueThread.issue_id == Issue.id).where(
            Issue.workspace_id == workspace_id, IssueThread.channel_id == channel.id,
        )).all()
        return IssueRoom(channel.name, tuple(LinkedIssue(issue.id, issue.title, issue.number) for issue in issues))

    def can_view_issue_room(self, email, room):
        from app.services.access_model import can_view_channel

        db, workspace_id = self._db()
        workspace = self._workspace()
        viewer = _person(db, workspace, email) if workspace is not None else None
        channel = self._issue_channel(room.name)
        return viewer is not None and channel is not None and can_view_channel(db, workspace_id, viewer, channel)

    def workspace_ref(self):
        workspace = self._workspace()
        return str(workspace.slug or workspace.id)

    def completion_sent(self, ref, requester):
        db, workspace_id = self._db()
        return db.scalar(select(NotificationRecord.id).where(
            NotificationRecord.workspace_id == workspace_id,
            NotificationRecord.kind == "issue_completed", NotificationRecord.action_ref == ref,
            NotificationRecord.recipient_email == requester,
        )) is not None


class PostgresDmNotices:
    def refresh_dm(self, refresh, when):
        db = _scope_state.get().store.db
        row = db.get(NotificationRecord, refresh.notice_id)
        row.message, row.title, row.created_at, row.channel_name = (
            refresh.message, refresh.title, when, refresh.channel_name,
        )
        db.flush()
