"""Approval HTTP validation against a fake driving port."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.boundary import approvals as boundary
from app.business.access import ApprovalCaller, WorkspaceCredentials
from app.business.approval_policy import ApprovalRefused, PolicyRule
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

@pytest.mark.parametrize(("status", "detail", "missing"), [
    (404, "Network not found", True),
    (403, "Admin role required", False),
    (400, "Unknown action kind", False),
])
def test_policy_route_passes_the_workspace_and_returns_the_original_refusal(
        client, inbox_workspace, approval_port, sign_in, status, detail, missing):
    approval_port.replace_policy.side_effect = ApprovalRefused(status, detail)
    headers = sign_in(inbox_workspace, "invalid-policy-viewer" if status != 400 else "invalid-policy-admin",
                      "viewer" if status != 400 else "admin")
    response = client.put("/v1/approval-policy", headers=headers, json={
        "network": "missing" if missing else inbox_workspace["id"],
        "rules": [{"kind": "unknown", "policy": "allow"}],
    })

    assert response.status_code == status
    assert response.json()["message"] == detail
    workspace, scope, rules, caller = approval_port.replace_policy.call_args.args
    assert (workspace.id if workspace else None) == (None if missing else inbox_workspace["id"])
    assert scope == "*"
    assert rules == [PolicyRule("unknown", "allow")]
    assert caller == WorkspaceCredentials(None, headers["Authorization"])

@pytest.mark.parametrize(("channel", "scope"), [(None, "*"), ("sandbox", "sandbox")])
def test_read_policy_passes_the_requested_scope(client, inbox_workspace, approval_port, channel, scope):
    approval_port.read_policy.return_value = {"scope": scope}
    params = {"network": inbox_workspace["id"]}
    if channel:
        params["channel"] = channel
    response = client.get("/v1/approval-policy", headers=machine(inbox_workspace), params=params)

    assert response.json()["data"]["scope"] == scope
    approval_port.read_policy.assert_called_once_with(inbox_workspace["id"], scope)

def test_tool_returns_a_policy_rejection_without_waiting(approval_port):
    bot = SimpleNamespace(workspace_id="workspace", agent_name="agent-alpha")
    approval_port.request_approval.return_value = {
        "id": "approval", "status": "rejected", "action": "Drop the table", "resolved_by": "policy", "note": None,
    }

    result = boundary.call_approval_tool(None, "workspace_request_approval", bot, {"c": "channel/general"},
                                         {"kind": "data_delete", "action": "Drop the table"})

    assert result["content"][0]["text"].startswith("REJECTED")
    approval_port.request_approval.assert_called_once()


def test_tool_refuses_to_request_approval_in_a_direct_chat(approval_port):
    bot = SimpleNamespace(workspace_id="workspace", agent_name="agent-alpha")

    result = boundary.call_approval_tool(None, "workspace_request_approval", bot, {"c": "human:mia@acme.test"},
                                         {"kind": "other", "action": "x"})

    assert result["isError"] and "room" in result["content"][0]["text"]
    approval_port.request_approval.assert_not_called()


def test_tool_cannot_check_an_unknown_approval(approval_port):
    bot = SimpleNamespace(workspace_id="workspace", agent_name="agent-alpha")
    approval_port.read_approval.side_effect = ApprovalRefused(404, "Approval not found")

    result = boundary.call_approval_tool(None, "workspace_check_approval", bot, {"c": "channel/general"},
                                         {"approval_id": "nope"})

    assert result["isError"]
    approval_port.read_approval.assert_called_once_with("workspace", "nope", "agent-alpha")

def test_approval_detail_passes_the_original_id_and_returns_it(client, inbox_workspace, approval_port):
    approval_port.read_approval.return_value = {"id": "approval"}

    response = client.get("/v1/approvals/approval", headers=machine(inbox_workspace),
                          params={"network": inbox_workspace["id"]})

    assert response.json()["data"]["id"] == "approval"
    approval_port.read_approval.assert_called_once_with(inbox_workspace["id"], "approval")
