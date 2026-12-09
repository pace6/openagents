"""Notification persistence in the caller's active Workspace scope."""

from dataclasses import asdict
from datetime import datetime, timezone

from sqlalchemy import func, or_, select, update

from app.business.notifications import (
    BADGE_SIGNAL_KINDS, SIGNAL_KINDS, NotificationAudience, NotificationInsert, NotificationOperations,
    NotificationPort, NotificationQuery, NotificationStager,
)
from app.infrastructure.issue_signals import issue_signal_channel
from app.infrastructure.postgres.access import PostgresWorkspaceAccess
from app.infrastructure.postgres.approvals import PostgresApprovals
from app.infrastructure.postgres.conversations import PostgresUnitOfWork, _scope_state, open_read_scope, schedule_effects
from app.models import NotificationRecord, Workspace
from app.services.notify import schedule_push
from app.services.unread_window import unread_cutoff_ms
from app.infrastructure.postgres.access_resources import hidden_channel_names


def notification_cutoff() -> datetime:
    return datetime.fromtimestamp(unread_cutoff_ms() / 1000, timezone.utc)


class PostgresNotifications:
    def insert(self, draft: NotificationInsert):
        db = _scope_state.get().store.db
        row = NotificationRecord(**asdict(draft))
        db.add(row)
        db.flush()
        return row

    def locate(self, notification_id: str):
        db = _scope_state.get().store.db
        row = db.execute(select(NotificationRecord).where(NotificationRecord.id == notification_id)).scalar_one_or_none()
        workspace = db.execute(select(Workspace).where(Workspace.id == row.workspace_id)).scalar_one_or_none() if row else None
        return row, workspace

    def page(self, workspace: str, query: NotificationQuery, audience: NotificationAudience):
        db = _scope_state.get().store.db
        selection = select(NotificationRecord).where(*self._audience(workspace, audience))
        if query.status:
            selection = selection.where(NotificationRecord.status == query.status)
        if query.is_read is not None:
            selection = selection.where(NotificationRecord.is_read == query.is_read)
        return db.scalars(selection.order_by(NotificationRecord.created_at.desc()).offset(query.offset).limit(query.limit)).all()

    def unread_count(self, workspace: str, audience: NotificationAudience):
        db = _scope_state.get().store.db
        return db.scalar(select(func.count(NotificationRecord.id)).where(
            *self._audience(workspace, audience),
            NotificationRecord.status == "active", NotificationRecord.is_read.is_(False),
        )) or 0

    def badge_unread(self, email):
        db = _scope_state.get().store.db
        return db.execute(select(func.count()).select_from(NotificationRecord).where(
            NotificationRecord.recipient_email == email,
            NotificationRecord.status == "active",
            NotificationRecord.is_read.is_(False),
            NotificationRecord.kind.in_(BADGE_SIGNAL_KINDS),
        )).scalar() or 0

    def _audience(self, workspace: str, audience: NotificationAudience):
        row = NotificationRecord
        criteria = [row.workspace_id == workspace]
        if audience.recipient is not None:
            criteria.append(or_(row.recipient_email.is_(None), row.recipient_email == audience.recipient))
        if audience.hidden_rooms:
            criteria.append(or_(row.channel_name.is_(None), row.channel_name.notin_(list(audience.hidden_rooms))))
        if audience.signal_recipient is not None:
            criteria.extend((row.recipient_email == audience.signal_recipient,
                             or_(row.kind.notin_(SIGNAL_KINDS), row.created_at >= audience.signal_cutoff)))
        if audience.kinds:
            criteria.append(row.kind.in_(audience.kinds))
        else:
            criteria.append(or_(row.kind.is_(None), row.kind.notin_(SIGNAL_KINDS)))
        return criteria

    def mark_read(self, row, when):
        row.is_read, row.read_at = True, when

    def mark_all_read(self, workspace, when):
        row = NotificationRecord
        return self._mark(when, row.workspace_id == workspace, row.is_read.is_(False), row.status == "active",
                          or_(row.kind.is_(None), row.kind.notin_(SIGNAL_KINDS)))

    def mark_channel_read(self, workspace, recipient, channel, when):
        row = NotificationRecord
        return self._mark(when, row.workspace_id == workspace, row.recipient_email == recipient,
                          row.channel_name == channel, row.kind.in_(SIGNAL_KINDS), row.is_read.is_(False))

    def _mark(self, when, *criteria):
        db = _scope_state.get().store.db
        return len(db.execute(update(NotificationRecord).where(*criteria).values(
            is_read=True, read_at=when,
        ).returning(NotificationRecord.id)).fetchall())

    def dismiss(self, row):
        row.status = "dismissed"

    def dismiss_issue(self, workspace, issue, rooms):
        db = _scope_state.get().store.db
        row = NotificationRecord
        for notification in db.scalars(select(row).where(
            row.workspace_id == workspace, row.status == "active",
            or_(row.channel_name.in_([issue_signal_channel(issue), *rooms]),
                (row.kind == "issue_completed") & row.action_ref.endswith(f":{issue}")),
        )):
            self.dismiss(notification)


class PostgresNotificationAccess:
    def hidden_rooms(self, workspace, viewer):
        store = _scope_state.get().store
        return frozenset(hidden_channel_names(store.db, workspace, store.authority.principal))


class PostgresNotificationDelivery:
    def schedule(self, push, after_commit):
        schedule_push(_scope_state.get().store.db, push, after_commit)


def notification_operations(work, notifications, approvals, workspace_access, staging) -> NotificationPort:
    return NotificationOperations(work, notifications, PostgresNotificationAccess(), approvals, notification_cutoff,
                                  workspace_access=workspace_access, staging=staging)


def badge_for_session(db, email: str) -> int:
    notifications = PostgresNotifications()
    operations = notification_operations(
        PostgresUnitOfWork(schedule_effects), notifications, PostgresApprovals(), PostgresWorkspaceAccess(),
        NotificationStager(notifications, PostgresNotificationDelivery()),
    )
    with open_read_scope(db, ""):
        return operations.badge(email)


def stage_notification_in_session(db, workspace, draft, *, after_commit=None):
    with open_read_scope(db, workspace):
        return NotificationStager(PostgresNotifications(), PostgresNotificationDelivery()).notify(
            workspace, draft, after_commit=after_commit,
        )
