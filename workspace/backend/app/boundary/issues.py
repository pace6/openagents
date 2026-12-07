"""Bind the Issues driving port to a request's existing database session."""

from contextlib import contextmanager

from fastapi import HTTPException

from app.access import role_at_least
from app.business.issues import IssueAttachmentReader, IssueRejected, IssuesPort, IssueViewer

_operations: IssuesPort
_STATUS = {"missing": 404, "forbidden": 403, "invalid": 422, "conflict": 409, "sign_in": 401}


def bind_issues(operations: IssuesPort, open_scope):
    global _operations, _open_scope
    _operations, _open_scope = operations, open_scope


def bind_legacy_issue_storage(discussion, signals):
    global _legacy_discussion, _legacy_signals
    _legacy_discussion, _legacy_signals = discussion, signals


def legacy_issue_discussion():
    return _legacy_discussion


def legacy_issue_signals():
    return _legacy_signals


@contextmanager
def issue_operations(db, workspace_id):
    with _open_scope(db, workspace_id):
        yield _operations


@contextmanager
def http_issues(db, workspace_id):
    try:
        with issue_operations(db, workspace_id) as operations:
            yield operations
    except IssueRejected as exc:
        raise HTTPException(_STATUS[exc.reason], str(exc)) from exc


def issue_viewer(viewer):
    if viewer.kind != "human" or not viewer.email:
        return IssueViewer()
    return IssueViewer(viewer.email, role_at_least(viewer.role, "admin"))


def issue_attachment_reader(viewer):
    return IssueAttachmentReader(viewer.kind, viewer.email, viewer.role, viewer.agent_name, viewer.owner_email)
