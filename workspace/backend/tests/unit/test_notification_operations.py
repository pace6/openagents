from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.business.notifications import (
    InboxPage, NotificationAudience, NotificationDraft, NotificationOperations, NotificationQuery,
    NotificationRefused, NotificationViewer,
)


CUTOFF = datetime(2026, 12, 1, tzinfo=timezone.utc)


class MemoryInbox:
    def __init__(self):
        self.calls = []
        self.row = SimpleNamespace(id="notice", action_ref="approval")
        self.workspace = SimpleNamespace(id="workspace")
        self.staged = False
        self.fail_write = False

    def open(self):
        self.calls.append("open")

    def write(self):
        self.staged = True

    def commit(self):
        assert self.staged
        self.staged = False
        self.calls.append("commit")

    def rollback(self):
        self.staged = False
        self.calls.append("rollback")

    def hidden_rooms(self, workspace, viewer):
        self.calls.append(("hidden", workspace, viewer))
        return frozenset({"private"})

    def page(self, workspace, query, audience):
        self.calls.append(("page", workspace, query, audience))
        return [self.row]

    def unread_count(self, workspace, audience):
        self.calls.append(("unread", workspace, audience))
        return 6

    def statuses(self, workspace, ids):
        self.calls.append(("approvals", workspace, ids))
        return {"approval": "pending"}

    def locate(self, notification_id):
        self.calls.append(("locate", notification_id))
        return self.row, self.workspace

    def notify(self, workspace, draft):
        self.calls.append(("notify", workspace, draft))
        if self.fail_write:
            raise RuntimeError("Notification insert failed")
        return self.row

    def mark_all_read(self, workspace, when):
        self.calls.append(("mark all", workspace))
        return 3

    def mark_channel_read(self, workspace, recipient, channel, when):
        self.calls.append(("mark channel", workspace, recipient, channel))
        return 1

    def mark_read(self, row, when):
        self.calls.append(("mark", row.id))

    def dismiss(self, row):
        self.calls.append(("dismiss", row.id))


@pytest.fixture
def inbox():
    memory = MemoryInbox()
    return memory, NotificationOperations(memory, memory, memory, memory, lambda: CUTOFF)


def test_personal_signals_use_same_audience_for_the_page_and_unread_count(inbox):
    memory, operations = inbox
    viewer = NotificationViewer(True, "reviewer@test")
    query = NotificationQuery("active", False, 25, 4, ("mention", "approval"))
    expected = NotificationAudience("reviewer@test", frozenset({"private"}), "reviewer@test", CUTOFF, query.kinds)

    page = operations.list_notifications("workspace", viewer, query)

    assert page == InboxPage([memory.row], 6, {"approval": "pending"})
    assert memory.calls == [("hidden", "workspace", viewer), ("page", "workspace", query, expected),
                            ("unread", "workspace", expected), ("approvals", "workspace", ["approval"])]


def test_machine_cannot_list_personal_signals_or_mark_a_channel(inbox):
    memory, operations = inbox
    viewer = NotificationViewer(False, None)
    assert operations.list_notifications("workspace", viewer, NotificationQuery(None, None, 50, 0, ("dm",))) == InboxPage((), 0, {})
    assert operations.mark_channel_read("workspace", viewer, "private") == 0
    assert not memory.calls


def test_inbox_writes_use_the_addressed_row_or_the_workspace_batch(inbox):
    memory, operations = inbox
    row = operations.locate("notice")
    operations.mark_read(row)
    assert operations.mark_all_read("workspace") == 3
    assert operations.mark_channel_read("workspace", NotificationViewer(True, "reviewer@test"), "private") == 1
    operations.dismiss(row)
    assert memory.calls == [
        ("locate", "notice"),
        "open", ("mark", "notice"), "commit",
        "open", ("mark all", "workspace"), "commit",
        "open", ("mark channel", "workspace", "reviewer@test", "private"), "commit",
        "open", ("dismiss", "notice"), "commit",
    ]


def test_notification_refuses_invalid_priority_and_rolls_back_a_failed_insert(inbox):
    memory, operations = inbox
    with pytest.raises(NotificationRefused, match="priority must be one of: high, low, normal"):
        operations.notify("workspace", NotificationDraft("system", "title", "message", priority="urgent"))
    assert not memory.calls
    memory.fail_write = True
    draft = NotificationDraft("system", "title", "message", push=False)
    with pytest.raises(RuntimeError, match="Notification insert failed"):
        operations.notify("workspace", draft)
    assert memory.calls == ["open", ("notify", "workspace", draft), "rollback"]
