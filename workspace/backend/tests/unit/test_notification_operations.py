from datetime import timedelta

import pytest

from app.business.access import WorkspaceCredentials
from app.business.notifications import (
    InboxPage, NotificationDraft, NotificationOperations, NotificationQuery, NotificationRefused, NotificationStager,
    NotificationViewer,
)
from tests.fakes.notifications import CREDENTIALS, CUTOFF, PERSON, VIEWER, MemoryInbox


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
    memory.approval_statuses[("workspace", "pending")] = "pending"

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


@pytest.mark.parametrize(("priority", "reason", "expected"), [
    ("normal", None, "task_completed"),
    ("high", None, "task_completed"),
])
def test_notification_reason_defaults_without_inferring_it_from_priority(inbox, priority, reason, expected):
    memory, operations = inbox
    row = operations.notify("workspace", NotificationDraft("system:job", "Result", "Ready", priority, reason=reason))

    assert memory.rows[row.id] is row
    push, = memory.effects
    assert (push.id, push.priority, push.reason) == (row.id, priority, expected)


def test_quiet_notification_still_inserts_without_registering_delivery(inbox):
    memory, operations = inbox
    row = operations.notify("workspace", NotificationDraft("system:job", "Quiet", "Ready", push=False))

    assert memory.rows[row.id] is row
    assert memory.calls == ["open", "insert", "commit"]
    assert memory.effects == []


@pytest.mark.parametrize(("kwargs", "expected_push"), [
    ({"push": False}, False),
    ({"priority": "high"}, True),
], ids=["no-push", "high-without-reason"])
def test_legacy_notify_delegates_the_original_push_setting_and_omitted_reason(monkeypatch, kwargs, expected_push):
    from app.infrastructure.postgres import notifications
    from app.services.notify import notify

    drafts = []
    monkeypatch.setattr(notifications, "stage_notification_in_session",
                        lambda _db, _workspace, draft, **_kwargs: drafts.append(draft))
    notify(object(), "workspace", source="system:test", title="t", message="m", **kwargs)

    draft, = drafts
    assert (draft.push, draft.reason) == (expected_push, None)
