"""Approval HTTP validation against a fake driving port."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.boundary import approvals as boundary
from app.business.access import ApprovalCaller, WorkspaceCredentials
from app.business.approval_policy import ApprovalRefused, PolicyRule
from app.business.approvals import ActionApproval, ApprovalDecision, ApprovalPort, ApprovalQuery, DecisionKind
from app.business.sharing import SharingDecisionRefused
from app.models import CloudAgentConfig, Node, WorkspaceMember
from app.services.bot_issues import run_reference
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

def test_create_approval_reports_the_first_failed_gate(client, inbox_workspace, approval_port):
    base = {"network": inbox_workspace["id"], "kind": "invalid", "action": "", "channel": ""}
    cases = [
        (base | {"network": "absent"}, {}, 404, "Network not found"),
        (base, {}, 401, "Invalid credentials"),
        (base, machine(inbox_workspace), 400, "Unsupported approval kind"),
        (base | {"kind": "external_send"}, machine(inbox_workspace), 400, "action is required"),
        (base | {"kind": "external_send", "action": "Send"}, machine(inbox_workspace), 400, "channel is required"),
    ]
    for body, headers, status, detail in cases:
        response = client.post("/v1/approvals", json=body, headers=headers)
        assert response.status_code == status
        assert response.json()["message"] == detail
    approval_port.request_approval.assert_not_called()


def test_approval_routes_keep_the_original_scoped_and_unscoped_node_gates(
        client, db, inbox_workspace, approval_port):
    wid = inbox_workspace["id"]
    db.add_all([
        Node(workspace_id=wid, node_key="approval-unscoped", token="approval-unscoped-token"),
        Node(workspace_id=wid, node_key="approval-scoped", token="approval-scoped-token",
             scope_channel="general", scope_agent="agent-alpha"),
        WorkspaceMember(workspace_id=wid, agent_name="agent-alpha"),
    ])
    db.commit()
    scoped = {"X-Workspace-Token": "approval-scoped-token"}
    unscoped = {"X-Workspace-Token": "approval-unscoped-token"}
    body = {"network": wid, "kind": "external_send", "channel": "general", "action": "Send"}
    approval_port.request_approval.return_value = approval_port.read_approval.return_value = {"id": "approval"}
    approval_port.decide_approval.side_effect = ApprovalRefused(403, "Sign in as a workspace member to resolve approvals")

    assert client.post("/v1/approvals", json=body, headers=scoped).json()["message"] == "Invalid credentials"
    assert client.get("/v1/approvals", params={"network": wid}, headers=scoped).status_code == 401
    assert client.get("/v1/approvals/approval", params={"network": wid}, headers=scoped).status_code == 401
    assert client.post("/v1/approvals", json=body, headers=unscoped).json()["data"]["id"] == "approval"
    detail = client.get("/v1/approvals/approval", params={"network": wid}, headers=unscoped)
    assert detail.json()["data"]["id"] == "approval"
    refusal = client.post("/v1/approvals/approval/approve", json={"network": wid}, headers=unscoped)
    assert refusal.status_code == 403
    assert refusal.json()["message"] == "Sign in as a workspace member to resolve approvals"

    tool = client.post("/v1/bot-tools/agent", params={"network": wid}, headers=machine(inbox_workspace),
                       json={"agent_name": "agent-alpha", "channel": "general", "tool": "workspace_check_approval",
                             "args": {"approval_id": "approval"}})
    assert tool.status_code == 422 and tool.json() == {"detail": "Unknown tool"}


def test_guest_session_is_not_an_approval_or_inbox_credential(client, inbox_workspace, approval_port):
    wid = inbox_workspace["id"]
    guest = {"X-Guest-Session": "guest-session"}
    approval_port.list_approvals.return_value = {"approvals": [], "pending_by_agent": {}}
    result = client.get("/v1/approvals", params={"network": wid}, headers=machine(inbox_workspace))
    assert result.json()["data"]["approvals"] == []
    for response in (
        client.get("/v1/approvals", params={"network": wid}, headers=guest),
        client.post("/v1/approvals", json={"network": wid, "channel": "general", "action": "Send"}, headers=guest),
        client.get("/v1/notifications", params={"network": wid}, headers=guest),
    ):
        assert response.status_code == 401 and response.json()["message"] == "Invalid credentials"


def test_legacy_token_approval_receipt_is_forwarded(client, inbox_workspace, approval_port):
    receipt = {"status": "approved", "resolved_by": "token", "resolved_by_role": "owner"}
    approval_port.decide_approval.return_value = SimpleNamespace(approval=receipt, wake=None)
    result = client.post("/v1/approvals/approval/approve", headers=machine(inbox_workspace),
                         json={"network": inbox_workspace["id"]})

    assert result.json()["data"] == receipt

def test_approval_list_and_detail_wire_accept_a_signed_viewer(
        client, inbox_workspace, approval_port, sign_in):
    wid = inbox_workspace["id"]
    headers = sign_in(inbox_workspace, "outsider", "viewer")
    approval_port.list_approvals.return_value = {"approvals": [{"id": "approval"}],
                                                 "pending_by_agent": {"declared-agent": 1}}
    approval_port.read_approval.return_value = {"id": "approval"}

    listed = client.get("/v1/approvals", params={"network": wid}, headers=headers)
    detail = client.get("/v1/approvals/approval", params={"network": wid}, headers=headers)

    assert listed.json()["data"] == {"approvals": [{"id": "approval"}], "pending_by_agent": {"declared-agent": 1}}
    assert detail.json()["data"]["id"] == "approval"
    approval_port.list_approvals.assert_called_once_with(wid, ApprovalQuery(None, None, None, None, 50))
    approval_port.read_approval.assert_called_once_with(wid, "approval")

def test_signed_approval_tool_uses_the_original_run_context_and_requesting_bot(
        client, db, inbox_workspace, approval_port, sign_in):
    wid = inbox_workspace["id"]
    sign_in(inbox_workspace, "caller")
    alpha, beta = [CloudAgentConfig(workspace_id=wid, agent_name=agent, provider="changbot",
                                   model="changbot", api_key="test", status="active")
                   for agent in ("agent-alpha", "agent-beta")]
    db.add_all([alpha, beta, *(WorkspaceMember(workspace_id=wid, agent_name=bot.agent_name) for bot in (alpha, beta))])
    db.commit()
    pending = {"id": "approval", "status": "pending", "resolved_by": None, "resolved_by_role": None,
               "note": None, "action": "Send a report", "required_role": "any"}
    approval_port.request_approval.return_value = pending

    def read(workspace, id, agent):
        assert (workspace, id) == (wid, "approval")
        if agent == "agent-beta":
            raise ApprovalRefused(404, "Approval not found")
        assert agent == "agent-alpha"
        return pending

    approval_port.read_approval.side_effect = read

    def call(bot, target, tool, **args):
        reference = run_reference(bot, target, "human:caller@issue.test")
        response = client.post("/v1/bot-tools", json={"reference": reference, "tool": tool, "args": args})
        return response.json()["data"]

    dm = call(alpha, "human:caller@issue.test", "workspace_request_approval", action="Send a report privately")
    assert dm == {
        "ok": False, "text": "Approvals are asked for in a room, not in a direct chat: ask the person here instead.",
    }
    asked = call(alpha, "channel/general", "workspace_request_approval", action="Send a report", kind="external_send",
                 source="openagents:agent-beta", requester_email="owner@issue.test")
    assert asked["ok"] and asked["text"].startswith("PENDING:")
    assert "then end your turn" in asked["text"]
    approval_port.request_approval.assert_called_once_with(wid, ActionApproval(
        "general", "agent-alpha", "external_send", "Send a report",
        requester_email="caller@issue.test", include_owner_on_receipt=False,
    ))
    assert call(alpha, "channel/general", "workspace_check_approval", approval_id="approval") == asked
    assert call(beta, "channel/general", "workspace_check_approval", approval_id="approval") == {
        "ok": False, "text": "No approval with that id that you asked for.",
    }


@pytest.mark.parametrize(("failure", "status"), [
    (SharingDecisionRefused(409, "The artifact changed after the agent asked. Reject this request and ask the agent again."),
     409),
    (OSError("object store failure"), 500),
], ids=["changed-bytes", "storage"])
def test_public_link_approval_maps_its_operation_failure(
        integration_app, inbox_workspace, sign_in, approval_port, failure, status):
    approval_port.decide_approval.side_effect = failure
    headers = sign_in(inbox_workspace, "file-owner")
    with TestClient(integration_app, raise_server_exceptions=False) as http:
        response = http.post("/v1/approvals/approval/approve", headers=headers, json={"network": inbox_workspace["id"]})

    assert response.status_code == status
    if status == 409:
        assert response.json()["detail"] == str(failure)
