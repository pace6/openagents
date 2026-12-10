"""Workspace inbox operations and the notification staging contract."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol

from app.business.access import Principal, WorkspaceAccess, WorkspaceCredentials, WorkspaceRef
from app.business.conversations import UnitOfWork
from app.business.shared_facts import Access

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
    # [DRIVING-PORT]: NotificationStaging.notify(workspace, draft, *, after_commit)
    def notify(self, workspace: str, draft: NotificationDraft, *,
               after_commit: AfterCommit | None = None) -> NotificationRow:
        """Use case: A3.1.
        Concept: a notification staged in the caller's transaction.
        Contract: stages the notification and flushes it to get its id; returns the row. Business Logic
        decides whether a push should follow: a push-enabled draft registers its dispatch after the
        caller's commit. The caller owns commit and rollback. Other Business Logic modules call it, and so
        does the legacy producers' entry (app/infrastructure/postgres/notifications.py).
        Not guaranteed: a commit, or a push for a stage with push disabled.
        """

    def dismiss_issue(self, workspace: str, issue: str, rooms: Sequence[str]) -> None:
        """Stages dismissal of the active notifications that point at the issue or at its retired rooms, in
        the Issue delete transaction. The caller owns commit and rollback.
        """


class NotificationWrites(Protocol):
    # [DRIVEN-PORT]: NotificationWrites.insert(draft)
    def insert(self, draft: NotificationInsert) -> NotificationRow:
        """Concept: notification writes in the caller's transaction.
        Contract: stages the notification and flushes to get its id; returns the row. The caller owns
        commit and rollback.
        Not guaranteed: a commit.
        """

    # [DRIVEN-PORT]: NotificationWrites.dismiss_issue(workspace, issue, rooms)
    def dismiss_issue(self, workspace: str, issue: str, rooms: Sequence[str]) -> None:
        """Concept: notification writes in the caller's transaction.
        Contract: stages dismissal of the Workspace's active notifications of the issue's signal channel or
        of the given rooms, and of the issue's completion notices, in the Issue transaction.
        Not guaranteed: a commit.
        """


class NotificationDelivery(Protocol):
    # [DRIVEN-PORT]: NotificationDelivery.schedule(push, after_commit)
    def schedule(self, push: NotificationPush, after_commit: AfterCommit | None) -> None:
        """Concept: push for a committed notification.
        Contract: registers delivery after the caller's commit. Infrastructure rechecks the notification on
        a separate session before sending. Legacy producers use the same Business Logic push decision and
        the same delivery primitive.
        Not guaranteed: push arrival, push order, or push for a missing row.
        """


class Notifications(Protocol):
    # [DRIVEN-PORT]: Notifications.locate(notification_id)
    def locate(self, notification_id: str) -> tuple[NotificationRow | None, WorkspaceRef | None]:
        """Concept: Workspace notifications and personal signals.
        Contract: returns the notification by id, in any Workspace, with its Workspace, for the following
        credential check; each is None when it is not found.
        """

    # [DRIVEN-PORT]: Notifications.page(workspace, query, audience)
    def page(self, workspace: str, query: NotificationQuery, audience: NotificationAudience) -> Sequence[NotificationRow]:
        """Concept: Workspace notifications and personal signals.
        Contract: returns a page of the Workspace's notifications for the operation's audience and signal
        criteria, filtered by the query's status and read state, newest first.
        Not guaranteed: that a recipient has access to a room.
        """

    # [DRIVEN-PORT]: Notifications.unread_count(workspace, audience)
    def unread_count(self, workspace: str, audience: NotificationAudience) -> int:
        """Concept: Workspace notifications and personal signals.
        Contract: counts the Workspace's active unread notifications for the same audience and kinds,
        independently of the page.
        """

    # [DRIVEN-PORT]: Notifications.badge_unread(email)
    def badge_unread(self, email: str) -> int:
        """Concept: Workspace notifications and personal signals.
        Contract: counts active unread mentions and direct messages addressed to the supplied person across
        Workspaces.
        """

    # [DRIVEN-PORT]: Notifications.mark_read(row, when)
    def mark_read(self, row: NotificationRow, when: datetime) -> None:
        """Concept: Workspace notifications and personal signals.
        Contract: stages the read marker on the loaded row, in the open unit of work.
        Not guaranteed: that a staged write commits.
        """

    # [DRIVEN-PORT]: Notifications.mark_all_read(workspace, when)
    def mark_all_read(self, workspace: str, when: datetime) -> int:
        """Concept: Workspace notifications and personal signals.
        Contract: marks all active unread non-signal rows of the Workspace read, in the open unit of work,
        and returns their count.
        Not guaranteed: that a staged write commits.
        """

    # [DRIVEN-PORT]: Notifications.mark_channel_read(workspace, recipient, channel, when)
    def mark_channel_read(self, workspace: str, recipient: str, channel: str, when: datetime) -> int:
        """Concept: Workspace notifications and personal signals.
        Contract: marks the recipient's unread signals in that channel read, in the open unit of work, and
        returns their count.
        Not guaranteed: that a staged write commits.
        """

    # [DRIVEN-PORT]: Notifications.dismiss(row)
    def dismiss(self, row: NotificationRow) -> None:
        """Concept: Workspace notifications and personal signals.
        Contract: stages dismissal of the loaded row, in the open unit of work.
        Not guaranteed: that a staged write commits.
        """


class NotificationApprovalStatuses(Protocol):
    # [DRIVEN-PORT]: NotificationApprovalStatuses.statuses(workspace, ids)
    def statuses(self, workspace: str, ids: Sequence[str]) -> dict[str, str]:
        """Concept: approval state for the inbox and badge.
        Contract: supplies the current status of the listed references in the Workspace.
        Not guaranteed: a notice for every approval.
        """

    # [DRIVEN-PORT]: NotificationApprovalStatuses.badge_pending(email)
    def badge_pending(self, email: str) -> int:
        """Concept: approval state for the inbox and badge.
        Contract: counts distinct pending approvals with a notice addressed to the supplied person across
        Workspaces, regardless of the notice's read or dismissal state.
        Not guaranteed: a count that holds across separate reads.
        """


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
    # [DRIVING-PORT]: NotificationPort.notify(workspace, draft)
    def notify(self, workspace: str, draft: NotificationDraft) -> NotificationRow:
        """Use case: A3.1.
        Concept: a notification a participant files.
        Contract: in one unit of work, stages the notification with a normal priority when none is given,
        and commits; returns the row. A push-enabled notification registers its dispatch after the commit.
        The entry refuses, in order, a missing Workspace (404), refused credentials (401) and an
        unsupported priority (400).
        Not guaranteed: push arrival.
        """

    # [DRIVING-PORT]: NotificationPort.read_notification(notification_id, caller)
    def read_notification(self, notification_id: str, caller: WorkspaceCredentials) -> NotificationRow:
        """Use case: A3.4.
        Concept: one notification, read by id or opened from a push.
        Contract: loads the notification and its Workspace, then asks Access about the credential; returns
        the row it loaded (mark_read and dismiss also write that same loaded row). It opens no unit of work and adds no audience check. It refuses a missing notification or
        Workspace (404), before a refused credential (401).
        """

    # [DRIVING-PORT]: NotificationPort.list_notifications(workspace, viewer, query)
    def list_notifications(self, workspace: str, viewer: Principal, query: NotificationQuery) -> InboxPage:
        """Use case: A3.2.
        Concept: a person's notifications and the unread count.
        Contract: returns the page of the Workspace's notifications, scoped for a person to their own rows
        and their readable rooms, with the unread count for the same audience and kinds, and the current
        Approval status of each row whose action names an approval. Signals need a signed-in person, are
        addressed to that person and inside the unread window; a caller who asks for signals without being
        one gets an empty page. A list that mixes signals and inbox items applies the personal audience to
        the whole list; the unread count does not depend on the page. A machine keeps the Workspace's
        scope. It opens no unit of work.
        """

    # [DRIVING-PORT]: NotificationPort.badge(email)
    def badge(self, email: str) -> int:
        """Use case: A3.3.
        Concept: the count on a person's phone badge.
        Contract: returns the person's unread active mentions and direct messages plus their distinct
        pending approvals, across Workspaces, capped at 999; zero for no email. A pending approval counts
        even when its notice was read or dismissed. The account entry and the
        APNs delivery (app/infrastructure/postgres/notifications.py) call it.
        """

    # [DRIVING-PORT]: NotificationPort.mark_read(notification_id, caller)
    def mark_read(self, notification_id: str, caller: WorkspaceCredentials) -> str:
        """Use case: A3.5.
        Concept: one notification marked read.
        Contract: loads and authorises the notification as `read_notification` does, then in one unit of
        work marks it read and commits, even for a repeat; returns its id.
        """

    # [DRIVING-PORT]: NotificationPort.mark_all_read(workspace)
    def mark_all_read(self, workspace: str) -> int:
        """Use case: A3.6.
        Concept: the active inbox items marked read.
        Contract: in one unit of work, marks all active unread non-signal rows of the Workspace read and
        commits; returns their count.
        """

    # [DRIVING-PORT]: NotificationPort.mark_channel_read(workspace, viewer, channel)
    def mark_channel_read(self, workspace: str, viewer: NotificationViewer, channel: str) -> int:
        """Use case: A3.7.
        Concept: a person's signals of one channel cleared.
        Contract: in one unit of work, marks the signed-in person's unread signals in that channel read and
        commits; returns their count. It answers zero without committing for any other caller.
        """

    # [DRIVING-PORT]: NotificationPort.dismiss(notification_id, caller)
    def dismiss(self, notification_id: str, caller: WorkspaceCredentials) -> str:
        """Use case: A3.8.
        Concept: one notification dismissed.
        Contract: loads and authorises the notification as `read_notification` does, then in one unit of
        work dismisses it and commits, even for a repeat; returns its id.
        """


class NotificationOperations:
    def __init__(self, work: UnitOfWork, notifications: Notifications, access: Access,
                 approvals: NotificationApprovalStatuses, unread_cutoff: Callable[[], datetime], *,
                 workspace_access: WorkspaceAccess, staging: NotificationStaging):
        self.notifications = notifications
        self.approvals = approvals
        self.work = work
        self.access = access
        self.unread_cutoff = unread_cutoff
        self.workspace_access = workspace_access
        self.staging = staging

    def badge(self, email: str) -> int:
        email = (email or "").strip().lower()
        if not email:
            return 0
        return min(MAX_BADGE, self.notifications.badge_unread(email) + self.approvals.badge_pending(email))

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

    def list_notifications(self, workspace: str, viewer: Principal, query: NotificationQuery) -> InboxPage:
        hidden = self.access.hidden_rooms(viewer) if viewer.is_human else frozenset()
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
