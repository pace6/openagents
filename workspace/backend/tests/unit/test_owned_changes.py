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
        self.rollbacks = 0
        self.fail_at = None
        self.marked = False

    def open(self):
        assert not self.pending, "A new operation may not open over a parent's staged state"
        self.marked = False

    def write(self):
        if self.fail_at == "write":
            raise RuntimeError("write failed")
        self.marked = True

    def commit(self):
        assert self.marked and self.pending
        if self.fail_at == "commit":
            raise RuntimeError("commit failed")
        self.commits.append(tuple(self.pending))
        self.pending.clear()
        self.marked = False


    def rollback(self):
        self.pending.clear()
        self.marked = False
        self.rollbacks += 1


class MemoryChanges:
    def __init__(self, work, owner):
        self.work = work
        self.owner = owner

    def record_change(self, event):
        self.work.pending.append((self.owner, event))
        if self.work.fail_at == "append":
            raise RuntimeError("append failed")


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


RECORDERS = [
    ("files", "record_file_change", FileChange(type=FileChangeKind.UPDATED, source="human:user",
                                              payload={"file_id": "file-1"})),
    ("entries", "record_entry_change", EntryChange(type=EntryChangeKind.UPDATED, source="openagents:bot",
                                                  payload={"entry_id": "entry-1"})),
    ("browser", "record_browser_change", BrowserChange(type=BrowserChangeKind.TAB_CLOSED, source="system",
                                                       payload={"tab_id": "tab-1", "reason": "idle"})),
]


@pytest.mark.parametrize(("owner", "record", "event"), RECORDERS)
def test_recorded_change_commits_after_parent_state(recorders, owner, record, event):
    operations, work = recorders
    work.pending.append(("state", event.payload))
    work.write()
    work.commit()
    getattr(operations[owner], record)(event)
    assert work.commits == [(("state", event.payload),), ((owner, event),)]


@pytest.mark.parametrize(("owner", "record", "event"), RECORDERS)
@pytest.mark.parametrize("step", ["append", "write", "commit"])
def test_record_failure_rolls_back_and_reraises(recorders, owner, record, event, step):
    operations, work = recorders
    work.fail_at = step
    with pytest.raises(RuntimeError, match=f"{step} failed"):
        getattr(operations[owner], record)(event)
    assert work.rollbacks == 1
    assert not work.pending and not work.commits
