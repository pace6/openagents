"""Notification delivery adapters with the caller's own PostgreSQL transaction."""

import pytest
from sqlalchemy.orm import sessionmaker

from app.business.access import WorkspaceCredentials
from app.business.notifications import NotificationPush
from app.infrastructure.postgres import notifications
from app.infrastructure.postgres.access import PostgresWorkspaceAccess
from app.infrastructure.postgres.conversations import open_read_scope
from app.models import DeviceToken, NotificationRecord, Workspace
from app.services import notify, push
from tests.postgres_helpers import pg  # noqa: F401


@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
def test_schedule_dispatches_only_on_caller_commit(db, monkeypatch, commit):
    """NotificationDelivery.schedule defers dispatch to the outcome of the caller's transaction."""
    row = Workspace(name="Release")
    db.add(row)
    db.flush()
    push = NotificationPush(
        "notice", str(row.id), "t", "m", "normal", "", "openagents:alpha",
        "task_completed", "", "", "",
    )
    sent = []
    monkeypatch.setattr(notify, "_dispatch", sent.append)

    with open_read_scope(db, row.id):
        notifications.PostgresNotificationDelivery().schedule(push, after_commit=None)
    assert sent == []

    if commit:
        db.commit()
        assert [snapshot["title"] for snapshot in sent] == ["t"]
    else:
        db.rollback()
        assert sent == []


def test_protected_workspace_refuses_missing_and_bad_tokens(db):
    """WorkspaceAccess.allowed refuses absent and unrecognized credentials for a protected Workspace."""
    workspace = Workspace(name="Protected", password_hash="workspace-token")
    db.add(workspace)
    db.commit()

    with open_read_scope(db, workspace.id):
        access = PostgresWorkspaceAccess()
        assert not access.allowed(workspace, WorkspaceCredentials(None, None))
        assert not access.allowed(workspace, WorkspaceCredentials("wrong", None))

@pytest.fixture
def delivery(db, monkeypatch):
    workspace = Workspace(name="Notification transport")
    db.add(workspace)
    db.commit()
    new_session = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(notify, "SessionLocal", new_session)
    monkeypatch.setattr(push, "SessionLocal", new_session)
    # Keep the post-commit effect on the test thread while still reading through a new session.
    monkeypatch.setattr(notify, "_dispatch", notify._send)
    return str(workspace.id)


def _notice(workspace, id="notif-1"):
    return NotificationRecord(id=id, workspace_id=workspace, title="Task needs your input",
                              message="Blocked", created_by="openagents:alpha", priority="high")


def _schedule(db, workspace, *, id="notif-1", message="\u201cShip it\u201d is blocked."):
    payload = NotificationPush(id, workspace, "Task needs your input", message, "high", "task-1",
                               "openagents:alpha", "approval", "", "", "")
    with open_read_scope(db, workspace):
        notifications.PostgresNotificationDelivery().schedule(payload, after_commit=None)


@pytest.fixture
def transport_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(push, "send_push",
                        lambda tokens, alert, data: (calls.append((tokens, alert, data)), ([], []))[1])
    return calls


def _device(db, workspace, prefs=None):
    db.add(DeviceToken(workspace_id=workspace, fcm_token="TOKEN-A", device_type="android",
                       bundle_id="org.openagents.mobile", user_email="test@example.com", prefs=prefs))
    db.commit()


def test_delivery_sends_the_original_alert_and_tap_payload(db, delivery, transport_calls):
    """NotificationDelivery.schedule delivers the persisted notification to the Workspace device."""
    db.add(_notice(delivery))
    _device(db, delivery)
    _schedule(db, delivery)
    db.commit()

    ((tokens, alert, data),) = transport_calls
    assert tokens == ["TOKEN-A"]
    assert (alert.title, alert.body) == ("Task needs your input", "\u201cShip it\u201d is blocked.")
    assert (data["notification_id"], data["channel"], data["reason"], data["event_type"]) == (
        "notif-1", "task-1", "approval", "workspace.notification",
    )


@pytest.mark.parametrize(("prefs", "calls"), [({"approvals": False}, 0), ({"allMessages": False}, 1)],
                         ids=["muted-approval", "unrelated-switch"])
def test_delivery_applies_the_matching_device_switch_only(db, delivery, transport_calls, prefs, calls):
    """NotificationDelivery.schedule respects the notification reason's preference."""
    db.add(_notice(delivery))
    _device(db, delivery, prefs)
    _schedule(db, delivery)
    db.commit()

    assert len(transport_calls) == calls


def test_delivery_is_quiet_without_devices(db, delivery, transport_calls):
    """NotificationDelivery.schedule skips transport when the Workspace has no devices."""
    db.add(_notice(delivery))
    db.commit()
    _schedule(db, delivery)
    db.commit()

    assert transport_calls == []


def test_delivery_truncates_the_original_long_body(db, delivery, transport_calls):
    """NotificationDelivery.schedule truncates a 500-character message to the stored push limit."""
    db.add(_notice(delivery))
    _device(db, delivery)
    _schedule(db, delivery, message="x" * 500)
    db.commit()

    ((_, alert, _),) = transport_calls
    assert len(alert.body) == 238 and alert.body.endswith("\u2026")


@pytest.fixture
def fanout_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(push, "fanout_for_notification", calls.append)
    return calls


@pytest.mark.parametrize("exists", [False, True], ids=["absent", "exists"])
def test_delivery_checks_for_the_exact_committed_notice(db, delivery, fanout_calls, exists):
    """NotificationDelivery.schedule dispatches only when a fresh reader can see the exact row."""
    id = "notif-1" if exists else "does-not-exist"
    db.add(_notice(delivery))
    db.commit()
    _schedule(db, delivery, id=id)
    db.commit()

    assert [snapshot["id"] for snapshot in fanout_calls] == (["notif-1"] if exists else [])


def test_delivery_does_not_fan_out_a_rolled_back_insert_after_an_unrelated_commit(db, delivery, fanout_calls):
    """NotificationDelivery.schedule rechecks the rolled-back row when a later commit fires the hook."""
    db.add(_notice(delivery))
    db.flush()
    _schedule(db, delivery)
    db.rollback()
    db.add(_notice(delivery, id="other"))
    db.commit()

    assert fanout_calls == []
