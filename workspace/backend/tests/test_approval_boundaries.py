"""Approval HTTP validation against a fake driving port."""

from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from app.boundary import approvals as boundary
from app.business.approvals import ApprovalPort
from tests.characterization_helpers import machine
from tests.test_notification_boundaries import inbox_workspace  # noqa: F401


@pytest.fixture
def approval_port(monkeypatch):
    port = Mock(spec=ApprovalPort)
    port.request_approval.return_value = {"id": "approval"}
    monkeypatch.setattr(boundary, "_operations", port)
    monkeypatch.setattr(boundary, "_open_scope", lambda *args, **kwargs: nullcontext())
    return port


@pytest.mark.parametrize(("fields", "credentialed", "message"), [
    ({"kind": "teleport"}, True, "Unsupported approval kind"),
    ({"action": "  "}, True, "action is required"),
    ({"channel": ""}, True, "channel is required"),
    ({}, False, "Invalid credentials"),
], ids=["kind", "action", "channel", "credentials"])
def test_create_approval_refuses_before_requesting_an_operation(
        client, inbox_workspace, approval_port, fields, credentialed, message):
    response = client.post(
        "/v1/approvals",
        headers=machine(inbox_workspace) if credentialed else {},
        json={"network": inbox_workspace["id"], "channel": "general",
              "kind": "external_send", "action": "Send incident note to 38 customers"} | fields,
    )

    if "kind" in fields:
        assert response.json()["message"] == message
    assert response.json()["code"] != 0
    approval_port.request_approval.assert_not_called()
