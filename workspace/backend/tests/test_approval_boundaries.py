"""Approval HTTP validation against a fake driving port."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.boundary import approvals as boundary
from app.business.access import ApprovalCaller
from app.business.approval_policy import ApprovalRefused
from app.business.approvals import ApprovalDecision, ApprovalPort, DecisionKind
from tests.characterization_helpers import machine
from tests.test_notification_boundaries import inbox_workspace, sign_in  # noqa: F401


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

def test_reject_approval_passes_the_original_decision_to_the_port(
        client, inbox_workspace, approval_port, sign_in):
    headers = sign_in(inbox_workspace, "mia")
    approval_port.decide_approval.return_value = SimpleNamespace(approval={"status": "rejected"}, wake=None)

    response = client.post("/v1/approvals/pending/reject", headers=headers, json={"network": inbox_workspace["id"]})

    assert response.json()["data"]["status"] == "rejected"
    workspace, approval_id, caller, decision = approval_port.decide_approval.call_args.args
    assert workspace.id == inbox_workspace["id"]
    assert (approval_id, caller, decision) == (
        "pending", ApprovalCaller("mia@issue.test", headers["Authorization"], None),
        ApprovalDecision(DecisionKind.REJECT, None),
    )


@pytest.mark.parametrize(("status", "detail"), [
    (404, "Approval not found"),
    (403, "This action requires any approval; your role is viewer"),
    (400, "Approval is already approved"),
])
def test_decision_route_maps_the_operation_refusal(client, inbox_workspace, approval_port, sign_in, status, detail):
    approval_port.decide_approval.side_effect = ApprovalRefused(status, detail)

    response = client.post("/v1/approvals/pending/approve", headers=sign_in(inbox_workspace, "mia"),
                           json={"network": inbox_workspace["id"]})

    assert response.json()["code"] == status
    assert response.json()["message"] == detail
