"""Bind Glance operations to the request session and the background entry."""

from contextlib import contextmanager

from app.business.glance import GlancePort

_operations: GlancePort


def bind_glance(operations: GlancePort, open_scope):
    global _operations, _open_scope
    _operations, _open_scope = operations, open_scope


@contextmanager
def glance_for(db, workspace_id):
    with _open_scope(db, workspace_id):
        yield _operations


def refresh_glance(workspace_id, viewer, by):
    _operations.refresh(workspace_id, viewer, by)
