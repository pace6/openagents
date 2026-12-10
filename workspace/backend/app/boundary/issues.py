"""Bind the Issues driving port to a request's existing database session."""

from contextlib import contextmanager

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.access import resolve_current_user, role_at_least, verify_workspace_access
from app.business.issue_discussion import IssueDiscussionPort, LinkedIssueRoom, SharingMode
from app.business.issues import IssueRecord, IssueRejected, IssuesPort, IssueViewer, issue_author as author_of
from app.business.shared_facts import RequestAgent
from app.boundary.access import resolve_viewer
from app.services.workspace_directory import resolve_workspace

_operations: IssuesPort
_discussion: IssueDiscussionPort
_STATUS = {"missing": 404, "forbidden": 403, "invalid": 422, "conflict": 409, "sign_in": 401}


def bind_issues(operations: IssuesPort, discussion: IssueDiscussionPort, open_scope):
    global _operations, _discussion, _open_scope
    _operations, _discussion, _open_scope = operations, discussion, open_scope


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


@contextmanager
def issue_discussions(db, workspace_id):
    with _open_scope(db, workspace_id):
        yield _discussion


@contextmanager
def http_issue_discussions(db, workspace_id):
    try:
        with issue_discussions(db, workspace_id) as operations:
            yield operations
    except IssueRejected as exc:
        raise HTTPException(_STATUS[exc.reason], str(exc)) from exc


def issue_for_room(db: Session, workspace_id: str, room: LinkedIssueRoom) -> IssueRecord | None:
    with issue_discussions(db, workspace_id) as issues:
        return issues.issue_for_room(room)


def issue_request_access(db: Session, workspace_id: str, issue: IssueRecord, agent: RequestAgent | None,
                         email: str | None) -> SharingMode:
    with issue_discussions(db, workspace_id) as issues:
        return issues.request_access(issue, agent, email)


def issue_shared_agents(db: Session, workspace_id: str) -> set[str]:
    with issue_discussions(db, workspace_id) as issues:
        return issues.shared_agents()


def issue_people(db: Session, workspace_id: str, issue: IssueRecord) -> set[str]:
    with issue_discussions(db, workspace_id) as issues:
        return issues.people(issue)


def issue_access(network, db, token, authorization, write=False):
    """The Issues REST entries' Workspace check: Workspace access for a read; a member-or-higher sign-in
    or an accepted machine credential for a write, refusing a signed-in viewer even with a shared
    Workspace credential. A Workspace with no shared credential and no sign-in requirement also accepts a
    request without a credential. An unknown Workspace answers 404, a refusal 403; invalid request fields
    answer 422.
    """
    workspace = resolve_workspace(db, network)
    if not workspace:
        raise HTTPException(404, "Workspace not found")
    if not verify_workspace_access(workspace, token, authorization, db, min_role="member" if write else None):
        raise HTTPException(403, "You do not have access to this action in this workspace")
    return workspace


def issue_author(db, authorization, source, source_name=None):
    user = resolve_current_user(db, authorization)
    return author_of(user.email if user else None, getattr(user, "display_name", None), source, source_name)


def require_issue_author(db, authorization, source, source_name=None):
    author = issue_author(db, authorization, source, source_name)
    if author is None:
        raise HTTPException(422, "Source must identify a human or agent")
    return author.source, author.name


def resolve_issue_viewer(db, workspace, token, authorization):
    """The caller of an Issues write, resolved before the operation locks the issue. Resolving can write
    the caller's user record on first sign-in; the entry uses the operation's request transaction, so a
    refusal or failed write rolls that record back with the operation.
    """
    return resolve_viewer(db, workspace, token, authorization)


def issue_viewer(viewer):
    if viewer.kind != "human" or not viewer.email:
        return IssueViewer()
    return IssueViewer(viewer.email, role_at_least(viewer.role, "admin"))
