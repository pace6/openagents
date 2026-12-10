"""Change records owned by Files, Knowledge and Browser."""

import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol
from uuid import uuid4

from app.business.conversations import UnitOfWork


class FileChangeKind(StrEnum):
    FOLDER_CREATED = "workspace.folder.created"
    FOLDER_RENAMED = "workspace.folder.renamed"
    FOLDER_DELETED = "workspace.folder.deleted"
    UPLOADED = "workspace.file.uploaded"
    UPDATED = "workspace.file.updated"
    DELETED = "workspace.file.deleted"
    RESTORED = "workspace.file.restored"
    TRASH_PURGED = "workspace.trash.purged"


class EntryChangeKind(StrEnum):
    CREATED = "workspace.knowledge.created"
    UPDATED = "workspace.knowledge.updated"
    DELETED = "workspace.knowledge.deleted"
    RESTORED = "workspace.knowledge.restored"
    FOLDER_RENAMED = "workspace.knowledge.folder_renamed"
    FOLDER_DELETED = "workspace.knowledge.folder_deleted"


class BrowserChangeKind(StrEnum):
    TAB_OPENED = "workspace.browser.tab.opened"
    TAB_NAVIGATED = "workspace.browser.tab.navigated"
    TAB_CLOSED = "workspace.browser.tab.closed"
    CONTEXT_CREATED = "workspace.browser.context.created"
    CONTEXT_DELETED = "workspace.browser.context.deleted"


@dataclass(frozen=True, kw_only=True)
class _Change:
    source: str
    payload: dict
    target: str = "core"
    id: str = field(default_factory=lambda: str(uuid4()))
    timestamp: int = field(default_factory=lambda: int(time.time() * 1000))
    metadata: dict = field(default_factory=dict)
    visibility: str = "channel"


@dataclass(frozen=True, kw_only=True)
class FileChange(_Change):
    type: FileChangeKind


@dataclass(frozen=True, kw_only=True)
class EntryChange(_Change):
    type: EntryChangeKind


@dataclass(frozen=True, kw_only=True)
class BrowserChange(_Change):
    type: BrowserChangeKind


class FileChangeEvents(Protocol):
    def record_change(self, change: FileChange) -> None: ...


class EntryChangeEvents(Protocol):
    def record_change(self, change: EntryChange) -> None: ...


class BrowserTabChangeEvents(Protocol):
    def record_change(self, change: BrowserChange) -> None: ...


class FileChangeRecording(Protocol):
    def stage_file_change(self, change: FileChange) -> None: ...
    def record_file_change(self, change: FileChange) -> None: ...


class EntryChangeRecording(Protocol):
    def record_entry_change(self, change: EntryChange) -> None: ...


class BrowserChangeRecording(Protocol):
    def stage_browser_change(self, change: BrowserChange) -> None: ...
    def record_browser_change(self, change: BrowserChange) -> None: ...


@contextmanager
def _recording(work: UnitOfWork):
    work.open()
    try:
        yield
        work.commit()
    except Exception:
        work.rollback()
        raise


class FileChanges:
    def __init__(self, work: UnitOfWork, files: FileChangeEvents):
        self.work = work
        self.files = files

    def stage_file_change(self, change: FileChange) -> None:
        self.files.record_change(change)
        self.work.write()

    def record_file_change(self, change: FileChange) -> None:
        with _recording(self.work):
            self.stage_file_change(change)


class EntryChanges:
    def __init__(self, work: UnitOfWork, entries: EntryChangeEvents):
        self.work = work
        self.entries = entries

    def record_entry_change(self, change: EntryChange) -> None:
        with _recording(self.work):
            self.entries.record_change(change)
            self.work.write()


class BrowserChanges:
    def __init__(self, work: UnitOfWork, browser: BrowserTabChangeEvents):
        self.work = work
        self.browser = browser

    def stage_browser_change(self, change: BrowserChange) -> None:
        self.browser.record_change(change)
        self.work.write()

    def record_browser_change(self, change: BrowserChange) -> None:
        with _recording(self.work):
            self.stage_browser_change(change)
