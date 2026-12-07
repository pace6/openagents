"""Persist each owner's change records in the Workspace event stream."""

from app.business.owned_changes import BrowserChange, EntryChange, FileChange
from app.infrastructure.postgres.network_events import _append_event


class PostgresFiles:
    def record_change(self, change: FileChange) -> None:
        _append_event(change)


class PostgresEntries:
    def record_change(self, change: EntryChange) -> None:
        _append_event(change)


class PostgresBrowserTabs:
    def record_change(self, change: BrowserChange) -> None:
        _append_event(change)
