"""Record events for file, knowledge and browser entries that own state writes."""

import logging

from app.access import verify_workspace_access
from app.business.owned_changes import (
    BrowserChange, BrowserChangeRecording, EntryChange, EntryChangeRecording, FileChange, FileChangeRecording,
)

logger = logging.getLogger(__name__)
_files: FileChangeRecording
_entries: EntryChangeRecording
_browser: BrowserChangeRecording


def bind_owned_change_recording(files: FileChangeRecording, entries: EntryChangeRecording,
                                browser: BrowserChangeRecording, open_scope) -> None:
    global _files, _entries, _browser, _open_scope
    _files, _entries, _browser = files, entries, browser
    _open_scope = open_scope


def _allowed(db, workspace, token) -> bool:
    # The event credential is separate from the request bearer. A scoped room
    # credential does not authorize any of these file, entry or browser events.
    if verify_workspace_access(workspace, token, None, db=db, min_role="member"):
        return True
    logger.warning("Rejected change record for workspace %s", workspace.id)
    return False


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


def record_entry_change(db, workspace, change: EntryChange, *, token) -> None:
    if _allowed(db, workspace, token):
        with _open_scope(db, str(workspace.id)):
            _entries.record_entry_change(change)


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
