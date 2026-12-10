"""Bind Glance operations to the request session and the background entry.

The Glance entries require, after the Workspace credential check, a signed-in person with an email and a
member, admin or owner role. A read takes its response snapshot before starting the background refresh,
and gives the worker the exact picker the read claimed. A valid picker change or put-away commits the
person's setting in the request transaction.
"""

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
