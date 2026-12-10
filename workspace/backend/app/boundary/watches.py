"""Translate Watch requests and scheduled work to the bound operations."""

from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone

from app.access import verify_workspace_access
from app.business.watches import (
    DEFAULT_EXPIRY_BATCH, WatchCaller, WatchFollowUp, WatchItem, WatchPort, WatchRecord, expire_watch_batch,
)
from app.boundary.access import resolve_viewer
from app.services.workspace_directory import resolve_workspace


_operations: WatchPort
_follow_up: WatchFollowUp
_open_scope: Callable[..., AbstractContextManager]


def bind_watches(operations: WatchPort, follow_up: WatchFollowUp, open_scope) -> None:
    global _operations, _follow_up, _open_scope
    _operations, _follow_up, _open_scope = operations, follow_up, open_scope


@contextmanager
def watch_request(db, ref, token, authorization, *, stop=False, agent=None, identify=True):
    """The caller of a Watch request. For monitor and list, `ref` names the Workspace; for stop, it names
    the watch, and the Workspace comes from `workspace_for_watch`, which refuses a missing watch or
    Workspace. The credential is checked with `verify_workspace_access` against that Workspace and the
    caller resolved with `resolve_viewer`, until the Sharing/Access slice moves those rules. The check
    accepts any recognized Workspace role, a matching shared credential, a Workspace-wide connection
    credential, or no credential when the Workspace has no shared credential and does not require sign-in.
    It refuses a deleted Workspace, an invalid signed-in identity and a room-scoped credential presented
    alone. A valid sign-in takes precedence; a bearer that repeats the machine credential is checked as
    the machine credential.
    """
    with _open_scope(db) as scope:
        if stop:
            workspace = scope.workspaces[_operations.workspace_for_watch(ref)]
        else:
            workspace = resolve_workspace(db, ref)
        if workspace is None:
            yield _operations, WatchCaller(None)
            return
        allowed = verify_workspace_access(workspace, token, authorization)
        if allowed and identify:
            scope.viewer = resolve_viewer(db, workspace, token, authorization, agent_name=agent)
        caller = WatchCaller(str(workspace.id), allowed, scope.viewer.machine if scope.viewer else False, scope.viewer)
        yield _operations, caller


def watch_follow_up() -> WatchFollowUp:
    return _follow_up


def wake_watchers(workspace: str, snapshot: dict) -> None:
    watch_follow_up().wake_watchers(workspace, WatchItem.from_event(snapshot))


async def expire_due_watches(db, now: datetime | None = None, limit: int = DEFAULT_EXPIRY_BATCH) -> int:
    with _open_scope(db):
        return await expire_watch_batch(_operations, now or datetime.now(timezone.utc), limit)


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
