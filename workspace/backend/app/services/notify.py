# -*- coding: utf-8 -*-
"""Notification push transport and the staging entry for legacy producers.

Legacy producers own their transaction and share the Business Logic staging
rule with the composed Notification operation. Delivery starts after commit
and rechecks the saved row on a fresh session before sending.
"""

import logging
import threading
from dataclasses import asdict

from sqlalchemy import event as sa_event, func, select

from app.business.notifications import (
    BADGE_SIGNAL_KINDS, REASON_APPROVAL, REASON_ERROR, REASON_TASK_COMPLETED, NotificationDraft, NotificationPush,
    stage_notification,
)
from app.database import SessionLocal
from app.models import NotificationRecord

logger = logging.getLogger(__name__)

def notify(
    db,
    workspace_id: str,
    *,
    source: str,
    title: str,
    message: str,
    priority: str = "normal",
    channel_name: str | None = None,
    thread_id: str | None = None,
    link_url: str | None = None,
    reason: str | None = None,
    push: bool = True,
    recipient_email: str | None = None,
    kind: str | None = None,
    action_ref: str | None = None,
    after_commit=None,
) -> NotificationRecord:
    """File an inbox notification and (unless `push=False`) send it.

    Returns the flushed record so callers can read its id. The caller owns the
    transaction — this does not commit.

    `push=False` is for notifications that belong in the inbox but do not
    justify a phone buzzing — worth finding later, not worth interrupting
    anyone for.
    """
    draft = NotificationDraft(source, title, message, priority, channel_name, thread_id, link_url,
                              reason, push, recipient_email, kind, action_ref)

    def insert(values):
        record = NotificationRecord(**asdict(values))
        db.add(record)
        db.flush()
        return record

    return stage_notification(workspace_id, draft, insert,
                              lambda snapshot, register: schedule_push(db, snapshot, register), after_commit)


def schedule_push(db, push: NotificationPush, after_commit=None) -> None:
    snapshot = asdict(push)
    if after_commit is None:
        sa_event.listen(db, "after_commit", lambda _session: _dispatch(snapshot), once=True)
    else:
        after_commit(lambda: _dispatch(snapshot))


def badge_unread(db, email: str) -> int:
    return db.execute(select(func.count()).select_from(NotificationRecord).where(
        NotificationRecord.recipient_email == email,
        NotificationRecord.status == "active",
        NotificationRecord.is_read.is_(False),
        NotificationRecord.kind.in_(BADGE_SIGNAL_KINDS),
    )).scalar() or 0

def _dispatch(snapshot: dict) -> None:
    """Hand the send to a daemon thread.

    A thread rather than FastAPI's BackgroundTasks because most callers are
    operations with no request object to hang a task on. The
    thread opens its own session (the caller's may be closed by now) and the
    FCM client is synchronous, so nothing here can block an event loop.
    """
    try:
        threading.Thread(
            target=_send,
            args=(snapshot,),
            name="notify-push",
            daemon=True,
        ).start()
    except Exception as e:  # pragma: no cover — thread spawn failure
        logger.warning("notify: could not spawn push thread: %s", e)


def _send(snapshot: dict) -> None:
    from app.services.push import fanout_for_notification

    try:
        if not _record_exists(snapshot.get("id")):
            # The `after_commit` hook is armed `once=True` but SQLAlchemy does
            # not disarm it on rollback: if the caller rolled this INSERT back
            # and later committed unrelated work in the same session, the hook
            # still fires. Re-checking against the database is what makes the
            # push follow the record rather than the listener — and it also
            # covers a notification dismissed between commit and this thread
            # starting. A phone must never receive a tap that 404s.
            logger.info(
                "notify: skipped push for notification=%s — record not present",
                snapshot.get("id"),
            )
            return
        fanout_for_notification(snapshot)
    except Exception as e:
        logger.warning(
            "notify: push failed for notification=%s: %s", snapshot.get("id"), e,
        )


def _record_exists(notification_id) -> bool:
    """Whether the committed row is really there, read on a fresh session."""
    if not notification_id:
        return False
    db = SessionLocal()
    try:
        return db.execute(
            select(NotificationRecord.id).where(NotificationRecord.id == notification_id)
        ).first() is not None
    finally:
        db.close()
