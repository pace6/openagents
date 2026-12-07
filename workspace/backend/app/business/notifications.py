"""Workspace inbox operations and the notification staging contract."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol

from app.business.conversations import UnitOfWork

SIGNAL_KINDS = ("dm", "mention", "issue")
VALID_PRIORITIES = ("high", "low", "normal")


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


class NotificationWorkspace(Protocol):
    id: str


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
class LocatedNotification:
    row: NotificationRow
    workspace: NotificationWorkspace


@dataclass(frozen=True)
class InboxPage:
    rows: Sequence[NotificationRow]
    unread_count: int
    approval_statuses: dict[str, str]


class NotificationStaging(Protocol):
    def notify(self, workspace: str, draft: NotificationDraft, *,
               after_commit: Callable[[Callable[[], None]], None] | None = None) -> NotificationRow: ...

    def dismiss_issue(self, workspace: str, issue: str, rooms: Sequence[str]) -> None: ...


class Notifications(NotificationStaging, Protocol):
    def locate(self, notification_id: str) -> tuple[NotificationRow | None, NotificationWorkspace | None]: ...

    def page(self, workspace: str, query: NotificationQuery, audience: NotificationAudience) -> Sequence[NotificationRow]: ...

    def unread_count(self, workspace: str, audience: NotificationAudience) -> int: ...

    def mark_read(self, row: NotificationRow, when: datetime) -> None: ...

    def mark_all_read(self, workspace: str, when: datetime) -> int: ...

    def mark_channel_read(self, workspace: str, recipient: str, channel: str, when: datetime) -> int: ...

    def dismiss(self, row: NotificationRow) -> None: ...


class NotificationAccess(Protocol):
    def hidden_rooms(self, workspace: str, viewer: NotificationViewer) -> frozenset[str]: ...


class NotificationApprovalStatuses(Protocol):
    def statuses(self, workspace: str, ids: Sequence[str]) -> dict[str, str]: ...


class NotificationPort(Protocol):
    def notify(self, workspace: str, draft: NotificationDraft) -> NotificationRow: ...

    def locate(self, notification_id: str) -> LocatedNotification: ...

    def read_notification(self, notification: LocatedNotification) -> NotificationRow: ...

    def list_notifications(self, workspace: str, viewer: NotificationViewer, query: NotificationQuery) -> InboxPage: ...

    def mark_read(self, notification: LocatedNotification) -> None: ...

    def mark_all_read(self, workspace: str) -> int: ...

    def mark_channel_read(self, workspace: str, viewer: NotificationViewer, channel: str) -> int: ...

    def dismiss(self, notification: LocatedNotification) -> None: ...


class NotificationOperations:
    def __init__(self, work: UnitOfWork, notifications: Notifications, access: NotificationAccess,
                 approvals: NotificationApprovalStatuses, unread_cutoff: Callable[[], datetime]):
        self.work = work
        self.notifications = notifications
        self.access = access
        self.approvals = approvals
        self.unread_cutoff = unread_cutoff

    def notify(self, workspace: str, draft: NotificationDraft) -> NotificationRow:
        priority = draft.priority or "normal"
        if priority not in VALID_PRIORITIES:
            raise NotificationRefused(400, f"priority must be one of: {', '.join(VALID_PRIORITIES)}")
        return self._commit(lambda: self.notifications.notify(workspace, replace(draft, priority=priority)))

    def locate(self, notification_id: str) -> LocatedNotification:
        row, workspace = self.notifications.locate(notification_id)
        if row is None:
            raise NotificationRefused(404, "Notification not found")
        if workspace is None:
            raise NotificationRefused(404, "Workspace not found")
        return LocatedNotification(row, workspace)

    def read_notification(self, notification: LocatedNotification) -> NotificationRow:
        return notification.row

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

    def mark_read(self, notification: LocatedNotification) -> None:
        self._commit(lambda: self.notifications.mark_read(notification.row, datetime.now(timezone.utc)))

    def mark_all_read(self, workspace: str) -> int:
        return self._commit(lambda: self.notifications.mark_all_read(workspace, datetime.now(timezone.utc)))

    def mark_channel_read(self, workspace: str, viewer: NotificationViewer, channel: str) -> int:
        if not (viewer.is_human and viewer.email):
            return 0
        return self._commit(lambda: self.notifications.mark_channel_read(
            workspace, viewer.email, channel, datetime.now(timezone.utc)))

    def dismiss(self, notification: LocatedNotification) -> None:
        self._commit(lambda: self.notifications.dismiss(notification.row))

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
