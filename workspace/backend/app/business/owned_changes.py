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
    # [DRIVEN-PORT]: FileChangeEvents.record_change(change)
    def record_change(self, change: FileChange) -> None:
        """Concept: the event of a change to a file, a folder or the trash.
        Contract: stages and flushes an upload, update, deletion, restore, folder creation, folder rename,
        folder deletion or trash purge event in the supplied unit of work, stamped with the later of its
        own time and the current time. A web project or live preview uses the upload event with its own
        media type.
        Not guaranteed: delivery to a live subscriber.
        """


class EntryChangeEvents(Protocol):
    # [DRIVEN-PORT]: EntryChangeEvents.record_change(change)
    def record_change(self, change: EntryChange) -> None:
        """Concept: the event of a change to a Knowledge entry or folder.
        Contract: stages and flushes the entry or folder event in the supplied unit of work, stamped with
        the later of its own time and the current time.
        Not guaranteed: delivery to a live subscriber.
        """


class BrowserTabChangeEvents(Protocol):
    # [DRIVEN-PORT]: BrowserTabChangeEvents.record_change(change)
    def record_change(self, change: BrowserChange) -> None:
        """Concept: changes to a browser tab or context.
        Contract: stages and flushes a tab open, navigation or close, or a context creation or deletion
        event in the supplied unit of work. A deletion can name a deleted context or the tab whose context
        was removed. An idle close includes its reason.
        Not guaranteed: delivery to a live subscriber.
        """


class FileChangeRecording(Protocol):
    # [DRIVING-PORT]: FileChangeRecording.stage_file_change(change)
    def stage_file_change(self, change: FileChange) -> None:
        """Use case: F1.1, F1.3.
        Concept: the event of a file change, staged with the change.
        Contract: stages the event in the caller's unit of work and marks a write; the caller commits.
        Files' event adapter (app/infrastructure/postgres/files.py) also calls it.
        Not guaranteed: a commit.
        """

    # [DRIVING-PORT]: FileChangeRecording.record_file_change(change)
    def record_file_change(self, change: FileChange) -> None:
        """Use case: F1.1, F1.2, F1.3, F1.4.
        Concept: the event of a committed file, folder or trash change.
        Contract: in its own unit of work, stages the event and commits. A failure rolls back and is
        raised: the change it records is already saved.
        Not guaranteed: delivery to a live subscriber.
        """


class EntryChangeRecording(Protocol):
    # [DRIVING-PORT]: EntryChangeRecording.record_entry_change(change)
    def record_entry_change(self, change: EntryChange) -> None:
        """Use case: K1.1, K1.2, K1.3.
        Concept: the event of a committed entry or folder change.
        Contract: in its own unit of work, stages the event and commits. A failure rolls back and is
        raised: the change it records is already saved. Knowledge's change recorder
        (app/infrastructure/postgres/knowledge_writes.py) calls it.
        Not guaranteed: delivery to a live subscriber.
        """


class BrowserChangeRecording(Protocol):
    # [DRIVING-PORT]: BrowserChangeRecording.stage_browser_change(change)
    def stage_browser_change(self, change: BrowserChange) -> None:
        """Use case: G1.1, G1.5.
        Concept: the event of a browser change, staged with the change.
        Contract: stages the event in the caller's unit of work and marks a write; the caller commits.
        Browser's lifecycle operations also call it.
        Not guaranteed: a commit.
        """

    # [DRIVING-PORT]: BrowserChangeRecording.record_browser_change(change)
    def record_browser_change(self, change: BrowserChange) -> None:
        """Use case: G1.1, G1.2.
        Concept: the event of a committed tab open or close.
        Contract: in its own unit of work, stages the event and commits. A failure rolls back and is
        raised. Browser's lifecycle operations also call it.
        Not guaranteed: delivery to a live subscriber.
        """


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
