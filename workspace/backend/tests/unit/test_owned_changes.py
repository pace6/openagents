"""Exercise owned change-record operations without adapters or effects."""

import pytest

from app.business.owned_changes import (
    BrowserChange, BrowserChangeKind, BrowserChanges, EntryChange, EntryChangeKind, EntryChanges,
    FileChange, FileChangeKind, FileChanges,
)


class MemoryWork:
    def __init__(self):
        self.pending = []
        self.commits = []
        self.marked = False

    def open(self):
        assert not self.pending, "A new operation may not open over a parent's staged state"
        self.marked = False

    def write(self):
        self.marked = True

    def commit(self):
        assert self.marked and self.pending
        self.commits.append(tuple(self.pending))
        self.pending.clear()
        self.marked = False


class MemoryChanges:
    def __init__(self, work, owner):
        self.work = work
        self.owner = owner

    def record_change(self, event):
        self.work.pending.append((self.owner, event))


@pytest.fixture
def recorders():
    work = MemoryWork()
    return {
        "files": FileChanges(work, MemoryChanges(work, "files")),
        "entries": EntryChanges(work, MemoryChanges(work, "entries")),
        "browser": BrowserChanges(work, MemoryChanges(work, "browser")),
    }, work


@pytest.mark.parametrize(("owner", "stage", "event"), [
    ("files", "stage_file_change", FileChange(type=FileChangeKind.UPLOADED, source="human:user",
                                             target="channel/room", payload={"file_id": "file-1"})),
    ("browser", "stage_browser_change", BrowserChange(type=BrowserChangeKind.TAB_NAVIGATED, source="system",
                                                     payload={"tab_id": "tab-1", "url": "https://example.test"})),
])
def test_staged_change_joins_the_parent_commit(recorders, owner, stage, event):
    operations, work = recorders
    work.pending.append(("state", event.payload))
    getattr(operations[owner], stage)(event)
    assert not work.commits and work.marked
    work.commit()
    assert work.commits == [(("state", event.payload), (owner, event))]


@pytest.mark.parametrize(("owner", "record", "event"), [
    ("files", "record_file_change", FileChange(type=FileChangeKind.UPDATED, source="human:user",
                                              payload={"file_id": "file-1"})),
    ("entries", "record_entry_change", EntryChange(type=EntryChangeKind.UPDATED, source="openagents:bot",
                                                  payload={"entry_id": "entry-1"})),
    ("browser", "record_browser_change", BrowserChange(type=BrowserChangeKind.TAB_CLOSED, source="system",
                                                       payload={"tab_id": "tab-1", "reason": "idle"})),
])
def test_recorded_change_commits_after_parent_state(recorders, owner, record, event):
    operations, work = recorders
    work.pending.append(("state", event.payload))
    work.write()
    work.commit()
    getattr(operations[owner], record)(event)
    assert work.commits == [(("state", event.payload),), ((owner, event),)]
