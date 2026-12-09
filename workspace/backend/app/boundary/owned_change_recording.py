"""Record events for file and browser entries that own state writes."""

import logging

from app.access import verify_workspace_access
from app.business.owned_changes import (
    BrowserChange, BrowserChangeRecording, FileChange, FileChangeRecording,
)

logger = logging.getLogger(__name__)
_files: FileChangeRecording
_browser: BrowserChangeRecording


def bind_owned_change_recording(files: FileChangeRecording, browser: BrowserChangeRecording, open_scope) -> None:
    global _files, _browser, _open_scope
    _files, _browser = files, browser
    _open_scope = open_scope


def _allowed(db, workspace, token) -> bool:
    # The event credential is separate from the request bearer. A scoped room
    # credential does not authorize any of these file or browser events.
    if verify_workspace_access(workspace, token, None, db=db, min_role="member"):
        return True
    logger.warning("Rejected change record for workspace %s", workspace.id)
    return False


def may_record_change(db, workspace, token) -> bool:
    """Whether the event credential may record a file or browser change, for an operation that records it."""
    return _allowed(db, workspace, token)


def stage_file_change(db, workspace, change: FileChange, *, token) -> bool:
    if not _allowed(db, workspace, token):
        return False
    with _open_scope(db, str(workspace.id), parent_owns_commit=True):
        _files.stage_file_change(change)
    return True


def record_file_change(db, workspace, change: FileChange, *, token) -> None:
    if _allowed(db, workspace, token):
        with _open_scope(db, str(workspace.id)):
            _files.record_file_change(change)


def stage_browser_change(db, workspace, change: BrowserChange, *, token) -> bool:
    if not _allowed(db, workspace, token):
        return False
    with _open_scope(db, str(workspace.id), parent_owns_commit=True):
        _browser.stage_browser_change(change)
    return True


def record_browser_change(db, workspace, change: BrowserChange, *, token) -> None:
    if _allowed(db, workspace, token):
        with _open_scope(db, str(workspace.id)):
            _browser.record_browser_change(change)
