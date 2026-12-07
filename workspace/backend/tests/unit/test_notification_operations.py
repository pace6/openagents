from copy import copy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.business.access import WorkspaceCredentials
from app.business.notifications import (
    InboxPage, NotificationDraft, NotificationOperations, NotificationQuery, NotificationRefused, NotificationStager,
    NotificationViewer, SIGNAL_KINDS,
)


CUTOFF = datetime(2026, 12, 1, tzinfo=timezone.utc)
PERSON = "reviewer@test"
VIEWER = NotificationViewer(True, PERSON)
CREDENTIALS = WorkspaceCredentials("workspace-token", None)


class MemoryInbox:
    def __init__(self):
        self.rows = {}
        self.workspaces = {"workspace": SimpleNamespace(id="workspace")}
        self.calls = []
        self.hidden = {"private"}
        self.approval_statuses = {}
        self.before_write = None
        self.wrote = False
        self.fail_write = False
        self.effects = []
        self.pending_effects = []

    def add(self, id, *, workspace_id="workspace", recipient_email=PERSON, kind=None, channel_name="visible",
            status="active", is_read=False, created_at=CUTOFF, action_ref=None):
        self.rows[id] = SimpleNamespace(
            id=id, workspace_id=workspace_id, recipient_email=recipient_email, kind=kind,
            channel_name=channel_name, status=status, is_read=is_read, created_at=created_at,
            read_at=None, action_ref=action_ref,
        )
        return self.rows[id]

    def open(self):
        assert self.before_write is None
        self.before_write = {id: copy(row) for id, row in self.rows.items()}
        self.calls.append("open")

    def write(self):
        assert self.before_write is not None
        self.wrote = True

    def commit(self):
        assert self.wrote
        self.wrote = False
        self.before_write = None
        self.calls.append("commit")
        callbacks, self.pending_effects = self.pending_effects, []
        for callback in callbacks:
            callback()

    def rollback(self):
        self.rows = self.before_write
        self.before_write = None
        self.wrote = False
        self.pending_effects.clear()
        self.calls.append("rollback")

    def hidden_rooms(self, workspace, viewer):
        return frozenset(self.hidden)

    def _visible(self, workspace, audience):
        for row in self.rows.values():
            if row.workspace_id != workspace or row.channel_name in audience.hidden_rooms:
                continue
            if audience.recipient is not None and row.recipient_email not in (None, audience.recipient):
                continue
            if audience.signal_recipient is not None:
                if row.recipient_email != audience.signal_recipient:
                    continue
                if row.kind in SIGNAL_KINDS and row.created_at < audience.signal_cutoff:
                    continue
            if audience.kinds and row.kind not in audience.kinds:
                continue
            if not audience.kinds and row.kind in SIGNAL_KINDS:
                continue
            yield row

    def page(self, workspace, query, audience):
        rows = [row for row in self._visible(workspace, audience)
                if (not query.status or row.status == query.status)
                and (query.is_read is None or row.is_read == query.is_read)]
        rows.sort(key=lambda row: row.created_at, reverse=True)
        return rows[query.offset:query.offset + query.limit]

    def unread_count(self, workspace, audience):
        return sum(row.status == "active" and not row.is_read for row in self._visible(workspace, audience))

    def statuses(self, workspace, ids):
        return {id: self.approval_statuses[id] for id in ids if id in self.approval_statuses}

    def locate(self, notification_id):
        self.calls.append(("locate", notification_id))
        row = self.rows.get(notification_id)
        return row, self.workspaces.get(row.workspace_id) if row else None

    def allowed(self, workspace, caller, *, minimum_role=None):
        self.calls.append(("authorization", workspace.id, caller))
        return caller == CREDENTIALS

    def insert(self, draft):
        assert self.before_write is not None
        self.calls.append("insert")
        if self.fail_write:
            raise RuntimeError("Notification insert failed")
        row = SimpleNamespace(id="notified", **asdict(draft))
        self.rows[row.id] = row
        return row

    def schedule(self, push, after_commit):
        assert self.before_write is not None
        self.calls.append("register push")

        def dispatch():
            assert self.before_write is None
            assert push.id in self.rows
            self.effects.append(push)
            self.calls.append("push")

        (after_commit or self.pending_effects.append)(dispatch)

    def mark_all_read(self, workspace, when):
        rows = [row for row in self.rows.values() if row.workspace_id == workspace and row.status == "active"
                and not row.is_read and row.kind not in SIGNAL_KINDS]
        for row in rows:
            self.mark_read(row, when)
        return len(rows)

    def mark_channel_read(self, workspace, recipient, channel, when):
        rows = [row for row in self.rows.values() if (row.workspace_id, row.recipient_email, row.channel_name)
                == (workspace, recipient, channel) and row.kind in SIGNAL_KINDS and not row.is_read]
        for row in rows:
            self.mark_read(row, when)
        return len(rows)

    def mark_read(self, row, when):
        row.is_read, row.read_at = True, when

    def dismiss(self, row):
        row.status = "dismissed"


@pytest.fixture
def inbox():
    memory = MemoryInbox()
    staging = NotificationStager(memory, memory)
    return memory, NotificationOperations(memory, memory, memory, memory, lambda: CUTOFF,
                                          workspace_access=memory, staging=staging)


def test_personal_signals_and_approvals_share_audience_but_only_signals_have_the_cutoff(inbox):
    memory, operations = inbox
    older = CUTOFF - timedelta(days=1)
    recent = CUTOFF + timedelta(days=1)
    memory.add("approval", kind="approval", action_ref="pending", created_at=older)
    memory.add("latest mention", kind="mention", created_at=recent)
    memory.add("old mention", kind="mention", created_at=older)
    memory.add("hidden mention", kind="mention", channel_name="private", created_at=recent)
    memory.add("other person's mention", kind="mention", recipient_email="other@test", created_at=recent)
    memory.add("unaddressed approval", kind="approval", recipient_email=None)
    memory.add("read mention", kind="mention", is_read=True, created_at=recent)
    memory.add("dismissed approval", kind="approval", status="dismissed")
    memory.add("other workspace approval", workspace_id="other", kind="approval")
    memory.approval_statuses["pending"] = "pending"

    page = operations.list_notifications("workspace", VIEWER, NotificationQuery("active", False, 1, 1, ("mention", "approval")))

    assert [row.id for row in page.rows] == ["approval"]
    assert page.unread_count == 2
    assert page.approval_statuses == {"pending": "pending"}


def test_inbox_without_signal_kinds_shows_public_and_addressee_rows(inbox):
    memory, operations = inbox
    memory.add("mine")
    memory.add("unaddressed", recipient_email=None)
    memory.add("hidden", channel_name="private")
    memory.add("someone else's", recipient_email="other@test")
    memory.add("my signal", kind="mention")

    page = operations.list_notifications("workspace", VIEWER, NotificationQuery(None, None, 50, 0, ()))

    assert {row.id for row in page.rows} == {"mine", "unaddressed"}
    assert page.unread_count == 2


def test_machine_cannot_list_personal_signals_or_mark_a_channel(inbox):
    memory, operations = inbox
    viewer = NotificationViewer(False, None)
    note = memory.add("signal", kind="dm", channel_name="private")
    assert operations.list_notifications("workspace", viewer, NotificationQuery(None, None, 50, 0, ("dm",))) == InboxPage((), 0, {})
    assert operations.mark_channel_read("workspace", viewer, "private") == 0
    assert not note.is_read
    assert not memory.calls


def test_inbox_writes_change_only_the_rows_each_operation_addresses(inbox):
    memory, operations = inbox
    addressed = memory.add("notice", recipient_email="other@test")
    other_inbox = memory.add("other inbox", recipient_email="other@test", channel_name="private")
    dismissed = memory.add("dismissed", status="dismissed")
    inbox_elsewhere = memory.add("outside", workspace_id="other")
    my_signal = memory.add("my signal", kind="mention", channel_name="private")
    their_signal = memory.add("their signal", kind="mention", recipient_email="other@test", channel_name="private")
    my_elsewhere = memory.add("my other signal", kind="dm", channel_name="other")

    assert operations.read_notification("notice", CREDENTIALS) is addressed
    assert operations.mark_read("notice", CREDENTIALS) == "notice"
    assert addressed.is_read and addressed.read_at is not None
    assert operations.mark_all_read("workspace") == 1
    assert other_inbox.is_read and not dismissed.is_read and not inbox_elsewhere.is_read
    assert not my_signal.is_read
    assert operations.mark_channel_read("workspace", VIEWER, "private") == 1
    assert my_signal.is_read and not their_signal.is_read and not my_elsewhere.is_read
    assert operations.dismiss("notice", CREDENTIALS) == "notice"
    assert addressed.status == "dismissed"
    assert other_inbox.status == my_signal.status == "active"
    assert memory.calls.count("commit") == 4


@pytest.mark.parametrize("operation", ["read_notification", "mark_read", "dismiss"])
def test_id_operations_refuse_missing_row_and_workspace_before_bad_credentials(inbox, operation):
    memory, operations = inbox
    readable = memory.add("notice")
    memory.add("orphan", workspace_id="missing")
    call = getattr(operations, operation)
    for row_id, message in (("missing", "Notification not found"), ("orphan", "Workspace not found")):
        with pytest.raises(NotificationRefused, match=message) as absent:
            call(row_id, WorkspaceCredentials(None, None))
        assert absent.value.status == 404
    assert memory.calls == [("locate", "missing"), ("locate", "orphan")]

    with pytest.raises(NotificationRefused, match="Invalid credentials") as refused:
        call("notice", WorkspaceCredentials(None, None))
    assert refused.value.status == 401
    assert not readable.is_read and readable.status == "active"
    assert "commit" not in memory.calls


def test_notification_push_runs_only_after_the_insert_commits(inbox):
    memory, operations = inbox
    row = operations.notify("workspace", NotificationDraft(
        "human:Person@Test", "Task waiting", "Check this", priority="high", recipient_email=" Reviewer@Test ",
        reason="approval", action_ref="request",
    ))
    assert memory.rows[row.id] is row
    assert memory.calls == ["open", "insert", "register push", "commit", "push"]
    assert len(memory.effects) == 1
    push = memory.effects[0]
    assert (push.id, push.reason, push.sender_email, push.recipient_email, push.action_ref) == (
        row.id, "approval", "person@test", PERSON, "request",
    )


def test_notification_refuses_invalid_priority_and_rolls_back_a_failed_insert(inbox):
    memory, operations = inbox
    with pytest.raises(NotificationRefused, match="priority must be one of: high, low, normal"):
        operations.notify("workspace", NotificationDraft("system", "title", "message", priority="urgent"))
    assert not memory.calls
    memory.fail_write = True
    with pytest.raises(RuntimeError, match="Notification insert failed"):
        operations.notify("workspace", NotificationDraft("system", "title", "message"))
    assert memory.calls == ["open", "insert", "rollback"]
    assert not memory.rows and not memory.effects
