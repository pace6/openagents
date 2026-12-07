"""Translate Watch requests and scheduled work to the bound operations."""

from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone

from app.business.watches import DEFAULT_EXPIRY_BATCH, WatchCaller, WatchFollowUp, WatchItem, WatchPort, WatchRecord


_operations: WatchPort
_follow_up: WatchFollowUp
_open_request: Callable[..., AbstractContextManager[WatchCaller]]
_open_scope: Callable[..., AbstractContextManager]


def bind_watches(operations: WatchPort, follow_up: WatchFollowUp, open_request, open_scope) -> None:
    global _operations, _follow_up, _open_request, _open_scope
    _operations, _follow_up, _open_request, _open_scope = operations, follow_up, open_request, open_scope


@contextmanager
def watch_request(db, ref, token, authorization, **options):
    with _open_request(db, ref, token, authorization, **options) as caller:
        yield _operations, caller


def watch_follow_up() -> WatchFollowUp:
    return _follow_up


def wake_watchers(workspace: str, snapshot: dict) -> None:
    watch_follow_up().wake_watchers(workspace, WatchItem.from_event(snapshot))


async def expire_due_watches(db, now: datetime | None = None, limit: int = DEFAULT_EXPIRY_BATCH) -> int:
    # The due pass owns the session, including any uncommitted timer fires.
    with _open_scope(db):
        due = _operations.expired_watches(now or datetime.now(timezone.utc), limit)
        for watch_id in due:
            await _operations.expire_watch(watch_id)
        return len(due)


def watch_payload(record: WatchRecord) -> dict:
    enrollment = record.enrollment
    return {
        "id": record.id,
        "watcher": enrollment.watcher,
        "origin_channel": enrollment.origin,
        "subject_kind": enrollment.subject.kind,
        "subject": enrollment.subject.name,
        "note": enrollment.note,
        "expires_at": enrollment.expires_at.isoformat() if enrollment.expires_at else None,
        "max_fires": enrollment.max_fires,
        "fires": record.fires,
        "status": record.status,
        "last_fired_at": record.last_fired_at.isoformat() if record.last_fired_at else None,
        "created_at": record.created_at.isoformat() if record.created_at else None,
    }
