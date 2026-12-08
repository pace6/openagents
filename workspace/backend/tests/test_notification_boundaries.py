"""HTTP request decoding and response mapping for the Approval and Notification ports."""

from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from app.boundary import approvals as approval_boundary, notifications as notification_boundary
from app.business.access import WorkspaceCredentials
from app.business.approval_policy import ApprovalRefused, PolicyRule
from app.business.approvals import ApprovalPort, ApprovalQuery
from app.business.notifications import (
    InboxPage, NotificationDraft, NotificationPort, NotificationQuery, NotificationRefused, NotificationViewer,
)
from app.models import Workspace
from tests.characterization_helpers import machine, sign_in  # noqa: F401
from tests.fakes.notifications import CUTOFF, MemoryInbox


@pytest.fixture
def inbox_workspace(db):
    # Workspace resolution and signed viewer lookup still use the Access database.
    workspace = Workspace(name="Notice Wire", slug="notice-wire", password_hash="notice-wire-token")
    db.add(workspace)
    db.commit()
    return {"id": workspace.id, "token": workspace.password_hash}


@pytest.fixture
def notice_port(monkeypatch):
    operation = Mock(spec=NotificationPort)
    memory = MemoryInbox()
    row = memory.add(
        "note-42", title="Quiet", message="staging is live", priority="high", channel_name="ops",
        thread_id="thread-42", link_url="/release/current", status="active", kind="approval",
        recipient_email="reader@issue.test", action_ref="approval-42",
    )
    monkeypatch.setattr(notification_boundary, "_operations", operation)
    monkeypatch.setattr(notification_boundary, "_open_scope", lambda *args, **kwargs: nullcontext())
    return operation, row


def _wire_notice(approval_status=None):
    return {
        "id": "note-42", "title": "Quiet", "message": "staging is live", "priority": "high",
        "is_read": False, "created_by": "openagents:alpha", "channel_name": "ops", "thread_id": "thread-42",
        "link_url": "/release/current", "status": "active", "kind": "approval", "action_ref": "approval-42",
        "approval_status": approval_status, "recipient_email": "reader@issue.test",
        "created_at": CUTOFF.isoformat(), "read_at": None,
    }


def test_create_notification_decodes_push_false_and_serializes_the_row(client, inbox_workspace, notice_port):
    port, row = notice_port
    port.notify.return_value = row

    response = client.post("/v1/notifications", headers=machine(inbox_workspace), json={
        "network": inbox_workspace["id"], "source": "system:job", "title": "Quiet", "message": "Done",
        "priority": None, "channel": "other", "thread_id": "own-thread", "link_url": "/reports/current",
        "reason": "approval", "push": False,
    })

    assert response.status_code == 200, response.text
    assert response.json() == {"code": 0, "message": "ok", "data": _wire_notice()}
    port.notify.assert_called_once_with(inbox_workspace["id"], NotificationDraft(
        "system:job", "Quiet", "Done", "normal", channel_name="other",
        thread_id="own-thread", link_url="/reports/current", reason="approval", push=False,
    ))


def test_notification_detail_returns_the_row_and_passes_path_and_headers(
        client, inbox_workspace, sign_in, notice_port):
    port, row = notice_port
    port.read_notification.return_value = row
    credentials = {**machine(inbox_workspace), **sign_in(inbox_workspace, "reader")}

    response = client.get("/v1/notifications/note-42", headers=credentials)

    assert response.status_code == 200, response.text
    assert response.json() == {"code": 0, "message": "ok", "data": _wire_notice()}
    port.read_notification.assert_called_once_with(
        "note-42", WorkspaceCredentials(credentials["X-Workspace-Token"], credentials["Authorization"]),
    )


def test_notification_detail_maps_a_missing_row(client, inbox_workspace, notice_port):
    port, _ = notice_port
    port.read_notification.side_effect = NotificationRefused(404, "Notification not found")

    response = client.get("/v1/notifications/absent", headers=machine(inbox_workspace))

    assert response.status_code == 404
    assert response.json() == {"code": 404, "message": "Notification not found", "data": None}
    port.read_notification.assert_called_once_with("absent", WorkspaceCredentials(inbox_workspace["token"], None))


def test_notification_detail_passes_missing_or_bad_credentials(client, notice_port):
    port, _ = notice_port
    port.read_notification.side_effect = NotificationRefused(401, "Invalid credentials")

    missing = client.get("/v1/notifications/note-42")
    assert missing.status_code == 401
    port.read_notification.assert_called_once_with("note-42", WorkspaceCredentials(None, None))

    port.read_notification.reset_mock()
    wrong = client.get("/v1/notifications/note-42", headers={"X-Workspace-Token": "wrong"})
    assert wrong.status_code == 401
    port.read_notification.assert_called_once_with("note-42", WorkspaceCredentials("wrong", None))


def test_notification_list_normalizes_query_and_serializes_approval_status(
        client, inbox_workspace, sign_in, notice_port):
    port, row = notice_port
    port.list_notifications.return_value = InboxPage((row,), 6, {"approval-42": "rejected"})
    headers = {**machine(inbox_workspace), **sign_in(inbox_workspace, "reader")}

    response = client.get("/v1/notifications", headers=headers, params={
        "network": inbox_workspace["id"], "status": "active", "is_read": "false",
        "limit": 2, "offset": 4, "kinds": " Mention, , APPROVAL ",
    })

    assert response.status_code == 200, response.text
    assert response.json() == {"code": 0, "message": "ok", "data": {
        "notifications": [_wire_notice("rejected")], "unread_count": 6,
    }}
    port.list_notifications.assert_called_once_with(
        inbox_workspace["id"], NotificationViewer(True, "reader@issue.test"),
        NotificationQuery("active", False, 2, 4, ("mention", "approval")),
    )


def test_policy_route_passes_custom_rule_and_maps_validation_error(client, inbox_workspace, monkeypatch, sign_in):
    port = Mock(spec=ApprovalPort)
    port.replace_policy.side_effect = ApprovalRefused(400, "Choose a current workspace member who can approve")
    monkeypatch.setattr(approval_boundary, "_operations", port)
    monkeypatch.setattr(approval_boundary, "_open_scope", lambda *args, **kwargs: nullcontext())
    headers = sign_in(inbox_workspace, "admin", "admin")
    rule = {"kind": "custom:release", "policy": "member", "description": "Publish release", "approver_email": "person@test"}

    response = client.put("/v1/approval-policy", headers=headers, json={
        "network": inbox_workspace["id"], "channel": " deploy ", "rules": [rule],
    })

    assert response.status_code == 400
    assert response.json() == {"code": 400, "message": "Choose a current workspace member who can approve", "data": None}
    assert port.replace_policy.call_count == 1
    args = port.replace_policy.call_args.args
    assert args[0].id == inbox_workspace["id"]
    assert args[1:] == ("deploy", [PolicyRule(**rule)], WorkspaceCredentials(None, headers["Authorization"]))


def test_approval_list_passes_normalized_filters_and_keeps_its_counts(
        client, inbox_workspace, monkeypatch, sign_in):
    port = Mock(spec=ApprovalPort)
    port.list_approvals.return_value = {"approvals": [{"id": "a"}], "pending_by_agent": {"alpha": 2}}
    monkeypatch.setattr(approval_boundary, "_operations", port)
    monkeypatch.setattr(approval_boundary, "_open_scope", lambda *args, **kwargs: nullcontext())
    headers = sign_in(inbox_workspace, "reviewer")

    response = client.get("/v1/approvals", headers=headers, params={
        "network": inbox_workspace["id"], "status": "pending", "channel": "engineering",
        "kind": " DEPLOY ", "assignee": " ME ", "limit": 12,
    })

    assert response.status_code == 200, response.text
    assert response.json() == {"code": 0, "message": "ok", "data": {
        "approvals": [{"id": "a"}], "pending_by_agent": {"alpha": 2},
    }}
    port.list_approvals.assert_called_once_with(
        inbox_workspace["id"], ApprovalQuery("pending", "engineering", "deploy", "reviewer@issue.test", 12),
    )

    port.list_approvals.reset_mock()
    default_response = client.get("/v1/approvals", headers=machine(inbox_workspace),
                                  params={"network": inbox_workspace["id"]})
    assert default_response.status_code == 200, default_response.text
    port.list_approvals.assert_called_once_with(inbox_workspace["id"], ApprovalQuery(None, None, None, None, 50))

def test_read_all_wire_passes_the_workspace_and_returns_the_original_count(
        client, inbox_workspace, sign_in, notice_port):
    port, _ = notice_port
    port.mark_all_read.return_value = 2
    response = client.patch("/v1/notifications/read-all", params={"network": inbox_workspace["id"]},
                            headers=sign_in(inbox_workspace, "reviewer"))

    assert response.json()["data"] == {"updated_count": 2}
    port.mark_all_read.assert_called_once_with(inbox_workspace["id"])


@pytest.mark.parametrize(("method", "suffix", "operation", "payload"), [
    ("PATCH", "/read", "mark_read", {"id": "note-42", "is_read": True}),
    ("DELETE", "", "dismiss", {"id": "note-42", "status": "dismissed"}),
], ids=["read", "dismiss"])
def test_inbox_id_write_returns_the_original_wire_fields(
        client, inbox_workspace, sign_in, notice_port, method, suffix, operation, payload):
    port, _ = notice_port
    write = getattr(port, operation)
    write.return_value = "note-42"
    headers = sign_in(inbox_workspace, "room-owner" if method == "PATCH" else "outsider")
    response = client.request(method, f"/v1/notifications/note-42{suffix}", headers=headers)

    assert response.json()["data"] == payload
    write.assert_called_once_with("note-42", WorkspaceCredentials(None, headers["Authorization"]))
