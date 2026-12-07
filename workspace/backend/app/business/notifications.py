"""Workspace inbox operations and the notification staging contract."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol

from app.business.access import WorkspaceAccess, WorkspaceCredentials, WorkspaceRef
from app.business.conversations import UnitOfWork

SIGNAL_KINDS = ("dm", "mention", "issue")
VALID_PRIORITIES = ("high", "low", "normal")
BADGE_SIGNAL_KINDS = ("mention", "dm")
MAX_BADGE = 999
REASON_APPROVAL = "approval"
REASON_TASK_COMPLETED = "task_completed"
REASON_ERROR = "error"


class NotificationRefused(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class NotificationRow(Protocol):
    id: str
    workspace_id: str
    title: str
    message: str
    priority: str
    is_read: bool
    created_by: str
    channel_name: str | None
    thread_id: str | None
    link_url: str | None
    status: str
    kind: str | None
    action_ref: str | None
    recipient_email: str | None
    created_at: datetime | None
    read_at: datetime | None


@dataclass(frozen=True)
class NotificationDraft:
    source: str
    title: str
    message: str
    priority: str = "normal"
    channel_name: str | None = None
    thread_id: str | None = None
    link_url: str | None = None
    reason: str | None = None
    push: bool = True
    recipient_email: str | None = None
    kind: str | None = None
    action_ref: str | None = None


@dataclass(frozen=True)
class NotificationInsert:
    workspace_id: str
    created_by: str
    title: str
    message: str
    priority: str
    channel_name: str | None
    thread_id: str | None
    link_url: str | None
    recipient_email: str | None
    kind: str | None
    action_ref: str | None


@dataclass(frozen=True)
class NotificationPush:
    id: str
    workspace_id: str
    title: str
    message: str
    priority: str
    channel_name: str
    source: str
    reason: str
    action_ref: str
    recipient_email: str
    sender_email: str


AfterCommit = Callable[[Callable[[], None]], None]


@dataclass(frozen=True)
class NotificationViewer:
    is_human: bool
    email: str | None


@dataclass(frozen=True)
class NotificationQuery:
    status: str | None
    is_read: bool | None
    limit: int
    offset: int
    kinds: tuple[str, ...]


@dataclass(frozen=True)
class NotificationAudience:
    recipient: str | None
    hidden_rooms: frozenset[str]
    signal_recipient: str | None
    signal_cutoff: datetime | None
    kinds: tuple[str, ...]


@dataclass(frozen=True)
class InboxPage:
    rows: Sequence[NotificationRow]
    unread_count: int
    approval_statuses: dict[str, str]


class NotificationStaging(Protocol):
    def notify(self, workspace: str, draft: NotificationDraft, *,
               after_commit: AfterCommit | None = None) -> NotificationRow: ...

    def dismiss_issue(self, workspace: str, issue: str, rooms: Sequence[str]) -> None: ...


class NotificationWrites(Protocol):
    def insert(self, draft: NotificationInsert) -> NotificationRow: ...

    def dismiss_issue(self, workspace: str, issue: str, rooms: Sequence[str]) -> None: ...


class NotificationDelivery(Protocol):
    def schedule(self, push: NotificationPush, after_commit: AfterCommit | None) -> None: ...


class Notifications(Protocol):
    def locate(self, notification_id: str) -> tuple[NotificationRow | None, WorkspaceRef | None]: ...

    def page(self, workspace: str, query: NotificationQuery, audience: NotificationAudience) -> Sequence[NotificationRow]: ...

    def unread_count(self, workspace: str, audience: NotificationAudience) -> int: ...

    def badge_unread(self, email: str) -> int: ...

    def mark_read(self, row: NotificationRow, when: datetime) -> None: ...

    def mark_all_read(self, workspace: str, when: datetime) -> int: ...

    def mark_channel_read(self, workspace: str, recipient: str, channel: str, when: datetime) -> int: ...

    def dismiss(self, row: NotificationRow) -> None: ...


class NotificationAccess(Protocol):
    def hidden_rooms(self, workspace: str, viewer: NotificationViewer) -> frozenset[str]: ...


class NotificationApprovalStatuses(Protocol):
    def statuses(self, workspace: str, ids: Sequence[str]) -> dict[str, str]: ...

    def badge_pending(self, email: str) -> int: ...


class NotificationBadge:
    def __init__(self, notifications: Notifications, approvals: NotificationApprovalStatuses):
        self.notifications = notifications
        self.approvals = approvals

    def badge(self, email: str) -> int:
        email = (email or "").strip().lower()
        if not email:
            return 0
        return min(MAX_BADGE, self.notifications.badge_unread(email) + self.approvals.badge_pending(email))


def _sender_from_source(source: str) -> str:
    if not isinstance(source, str) or not source.startswith("human:"):
        return ""
    email = source.removeprefix("human:").strip().lower()
    return email if "@" in email else ""


def stage_notification(workspace: str, draft: NotificationDraft,
                       insert: Callable[[NotificationInsert], NotificationRow],
                       schedule: Callable[[NotificationPush, AfterCommit | None], None],
                       after_commit: AfterCommit | None = None) -> NotificationRow:
    row = insert(NotificationInsert(
        str(workspace), draft.source, draft.title, draft.message, draft.priority or "normal", draft.channel_name,
        draft.thread_id, draft.link_url, (draft.recipient_email or "").strip().lower() or None, draft.kind, draft.action_ref,
    ))
    if draft.push:
        schedule(NotificationPush(
            row.id, str(workspace), draft.title, draft.message, row.priority, draft.channel_name or "", draft.source,
            draft.reason or REASON_TASK_COMPLETED, row.action_ref or "", row.recipient_email or "",
            _sender_from_source(draft.source),
        ), after_commit)
    return row


class NotificationStager:
    def __init__(self, records: NotificationWrites, delivery: NotificationDelivery):
        self.records = records
        self.delivery = delivery

    def notify(self, workspace, draft, *, after_commit=None):
        return stage_notification(workspace, draft, self.records.insert, self.delivery.schedule, after_commit)

    def dismiss_issue(self, workspace, issue, rooms):
        self.records.dismiss_issue(workspace, issue, rooms)


class NotificationPort(Protocol):
    def notify(self, workspace: str, draft: NotificationDraft) -> NotificationRow: ...

    def read_notification(self, notification_id: str, caller: WorkspaceCredentials) -> NotificationRow: ...

    def list_notifications(self, workspace: str, viewer: NotificationViewer, query: NotificationQuery) -> InboxPage: ...

    def badge(self, email: str) -> int: ...

    def mark_read(self, notification_id: str, caller: WorkspaceCredentials) -> str: ...

    def mark_all_read(self, workspace: str) -> int: ...

    def mark_channel_read(self, workspace: str, viewer: NotificationViewer, channel: str) -> int: ...

    def dismiss(self, notification_id: str, caller: WorkspaceCredentials) -> str: ...


class NotificationOperations(NotificationBadge):
    def __init__(self, work: UnitOfWork, notifications: Notifications, access: NotificationAccess,
                 approvals: NotificationApprovalStatuses, unread_cutoff: Callable[[], datetime], *,
                 workspace_access: WorkspaceAccess, staging: NotificationStaging):
        super().__init__(notifications, approvals)
        self.work = work
        self.access = access
        self.unread_cutoff = unread_cutoff
        self.workspace_access = workspace_access
        self.staging = staging

    def notify(self, workspace: str, draft: NotificationDraft) -> NotificationRow:
        priority = draft.priority or "normal"
        if priority not in VALID_PRIORITIES:
            raise NotificationRefused(400, f"priority must be one of: {', '.join(VALID_PRIORITIES)}")
        return self._commit(lambda: self.staging.notify(workspace, replace(draft, priority=priority)))

    def _authorized_notification(self, notification_id: str, caller: WorkspaceCredentials) -> NotificationRow:
        row, workspace = self.notifications.locate(notification_id)
        if row is None:
            raise NotificationRefused(404, "Notification not found")
        if workspace is None:
            raise NotificationRefused(404, "Workspace not found")
        if not self.workspace_access.allowed(workspace, caller):
            raise NotificationRefused(401, "Invalid credentials")
        return row

    def read_notification(self, notification_id: str, caller: WorkspaceCredentials) -> NotificationRow:
        return self._authorized_notification(notification_id, caller)

    def list_notifications(self, workspace: str, viewer: NotificationViewer, query: NotificationQuery) -> InboxPage:
        hidden = self.access.hidden_rooms(workspace, viewer) if viewer.is_human else frozenset()
        signals = any(kind in SIGNAL_KINDS for kind in query.kinds)
        if signals and not (viewer.is_human and viewer.email):
            return InboxPage((), 0, {})
        audience = NotificationAudience(viewer.email or "" if viewer.is_human else None, hidden,
                                        viewer.email if signals else None,
                                        self.unread_cutoff() if signals else None, query.kinds)
        rows = self.notifications.page(workspace, query, audience)
        unread = self.notifications.unread_count(workspace, audience)
        statuses = self.approvals.statuses(workspace, [row.action_ref for row in rows if row.action_ref])
        return InboxPage(rows, unread, statuses)

    def mark_read(self, notification_id: str, caller: WorkspaceCredentials) -> str:
        row = self._authorized_notification(notification_id, caller)
        self._commit(lambda: self.notifications.mark_read(row, datetime.now(timezone.utc)))
        return row.id

    def mark_all_read(self, workspace: str) -> int:
        return self._commit(lambda: self.notifications.mark_all_read(workspace, datetime.now(timezone.utc)))

    def mark_channel_read(self, workspace: str, viewer: NotificationViewer, channel: str) -> int:
        if not (viewer.is_human and viewer.email):
            return 0
        return self._commit(lambda: self.notifications.mark_channel_read(
            workspace, viewer.email, channel, datetime.now(timezone.utc)))

    def dismiss(self, notification_id: str, caller: WorkspaceCredentials) -> str:
        row = self._authorized_notification(notification_id, caller)
        self._commit(lambda: self.notifications.dismiss(row))
        return row.id

    def _commit(self, stage):
        self.work.open()
        try:
            result = stage()
            self.work.write()
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        return result
