"""Open the caller's session for a Notifications driving call."""

from contextlib import contextmanager

from app.business.notifications import NotificationPort

_operations: NotificationPort


def bind_notifications(operations: NotificationPort, open_scope):
    global _operations, _open_scope
    _operations, _open_scope = operations, open_scope


@contextmanager
def notification_operations(db, workspace="", **scope):
    with _open_scope(db, workspace, **scope):
        yield _operations
