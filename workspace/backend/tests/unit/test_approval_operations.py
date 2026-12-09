from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.business.approval_policy import ApprovalRefused, PolicyRule, validate_rules
from app.business.access import ApprovalCaller, DecisionActor, WorkspaceCredentials
from app.business.approvals import (
    ActionApproval, ApprovalDecision, ApprovalOperations, DecisionKind, HeldApprovalDraft, SpecialApprovalKind,
)
from tests.fakes.approvals import MemoryApproval



@pytest.fixture
def approvals():
    memory = MemoryApproval()
    return memory, ApprovalOperations(memory, memory, memory, memory, memory, memory, memory,
                                      memory, memory, memory, 24, workspace_access=memory)


@pytest.mark.parametrize("kind,owner,rules,requester,expected,role,assignee", [
    ("repo_read", None, [], None, "approved", "any", None),
    ("external_send", None, [], None, "pending", "admin", None),
    ("external_send", "owner@test", [], None, "pending", "any", "owner@test"),
    ("repo_read", "owner@test", [{"kind": "repo_read", "policy": "allow"}], "asker@test", "pending", "any", "owner@test"),
    ("repo_read", "owner@test", [{"kind": "repo_read", "policy": "block"}], "asker@test", "rejected", "any", None),
])
def test_request_verdict_and_commit_boundaries(approvals, kind, owner, rules, requester, expected, role, assignee):
    memory, operation = approvals
    memory.owner, memory.rules = owner, rules
    result = operation.request_approval(memory.workspace_row, ActionApproval(
        "task:review", "agent", kind, "Review report", requester_email=requester,
    ))
    assert (result["status"], result["required_role"], result["assignee_email"]) == (expected, role, assignee)
    assert result["request_event_id"] == "message"
    commits = [index for index, item in enumerate(memory.calls) if isinstance(item, tuple) and item[0] == "commit"]
    assert len(commits) == 2
    if expected == "pending":
        assert commits[0] < memory.calls.index("park") < commits[1]
        assert memory.calls[commits[0] + 2][0] == "notification"
    else:
        assert "park" not in memory.calls


def test_uncertain_named_condition_applies_and_partial_vote_keeps_task_parked(approvals):
    memory, operation = approvals
    memory.rules = [
        {"kind": "custom:team", "policy": "member", "description": "Reviewer", "approver_email": "reviewer@test"},
        {"kind": "custom:other", "policy": "member", "description": "Second", "approver_email": "other@test"},
    ]
    initial = operation.request_approval(memory.workspace_row, ActionApproval("task:review", "agent", "repo_read", "Read"))
    assert "safeguard retained" in initial["note"]
    assert initial["policy_requirements"]["members"] == ["other@test", "reviewer@test"]
    memory.calls.clear()
    staged_before = len(memory.messages)
    pending = operation.decide_approval(memory.workspace_row, initial["id"], ApprovalCaller("reviewer@test", None, None),
                                        ApprovalDecision(DecisionKind.APPROVE, " note "))
    assert pending.approval["status"] == "pending"
    assert pending.approval["policy_requirements"]["approved_by"] == ["reviewer@test"]
    assert pending.approval["policy_requirements"]["decisions"][0]["note"] == "note"
    assert memory.calls[:3] == ["open", "lock", "actor"]
    assert memory.calls.count(("commit", ("pending",))) == 2
    assert memory.task_row.status == "need_input" and pending.wake is None
    assert memory.records[0].resolution_event_id is None
    (notice,) = memory.messages[staged_before:]
    assert notice.source == "human:reviewer@test"
    assert notice.payload["message_type"] == "approval"
    assert notice.metadata["target_agents"] == ["__no_response__"]


def test_named_reviewer_and_required_role_both_approve(approvals):
    memory, operation = approvals
    memory.rules = [
        {"kind": "deploy", "policy": "admin"},
        {"kind": "custom:review", "policy": "member", "description": "Review", "approver_email": "member@test"},
    ]
    memory.matches = {"0": "match"}
    initial = operation.request_approval(memory.workspace_row, ActionApproval("task:review", "agent", "deploy", "Deploy"))
    memory.actor = DecisionActor("member@test", "Named Member", "member")
    approve = ApprovalDecision(DecisionKind.APPROVE, None)
    pending = operation.decide_approval(memory.workspace_row, initial["id"], ApprovalCaller("member@test", None, None), approve)
    assert pending.approval["status"] == "pending"
    assert pending.approval["policy_requirements"]["approved_by"] == ["member@test"]
    assert not pending.approval["policy_requirements"]["role_approved"]
    assert pending.wake is None

    memory.actor = DecisionActor("reviewer@test", "Admin", "admin")
    result = operation.decide_approval(memory.workspace_row, initial["id"], ApprovalCaller("reviewer@test", None, None), approve)
    assert result.approval["status"] == "approved"
    assert result.approval["policy_requirements"]["approved_by"] == ["member@test", "reviewer@test"]
    assert result.approval["policy_requirements"]["role_approved"]


def test_terminal_approval_reads_hosted_delivery_after_commit(approvals):
    memory, operation = approvals
    initial = operation.request_approval(memory.workspace_row, ActionApproval("task:review", "agent", "deploy", "Deploy"))
    memory.wake = SimpleNamespace(id="message")
    memory.calls.clear()
    result = operation.decide_approval(memory.workspace_row, initial["id"], ApprovalCaller("reviewer@test", None, None),
                                       ApprovalDecision(DecisionKind.APPROVE, None))
    assert result.approval["status"] == "approved"
    assert result.wake is memory.wake
    assert memory.calls[-2:] == [("commit", ("approved",)), ("delivery", True)]


def test_held_work_draft_refuses_a_consent_kind():
    with pytest.raises(ValueError, match="Only held work"):
        HeldApprovalDraft("room", "agent", SpecialApprovalKind.AGENT_CONSENT, "action", "details", "reviewer@test", {})


def test_policy_replacement_refuses_missing_workspace_then_admin_before_validation(approvals):
    memory, operation = approvals
    caller = WorkspaceCredentials(None, None)
    invalid = [PolicyRule("unknown", "allow")]
    with pytest.raises(ApprovalRefused, match="Network not found") as missing:
        operation.replace_policy(None, "*", invalid, caller)
    assert missing.value.status == 404
    assert memory.calls == []
    with pytest.raises(ApprovalRefused, match="Admin role required") as denied:
        operation.replace_policy(memory.workspace_row, "*", invalid, caller)
    assert denied.value.status == 403
    assert memory.calls == [("workspace access", "workspace", "admin")]
    memory.may_edit = True
    with pytest.raises(ApprovalRefused, match="Unknown action kind") as invalid_rule:
        operation.replace_policy(memory.workspace_row, "*", invalid, caller)
    assert invalid_rule.value.status == 400
    assert memory.rules == []
    saved = operation.replace_policy(memory.workspace_row, "*", [PolicyRule("deploy", "allow")], caller)
    assert saved["saved"] == [{"kind": "deploy", "policy": "allow"}]

@pytest.mark.parametrize(("first", "second", "status"), [
    (DecisionKind.REJECT, DecisionKind.APPROVE, "rejected"),
    (DecisionKind.APPROVE, DecisionKind.REJECT, "approved"),
])
def test_terminal_decision_uses_current_actor_and_checks_row_before_access(approvals, first, second, status):
    memory, operation = approvals
    initial = operation.request_approval(memory.workspace_row, ActionApproval("task:review", "agent", "deploy", "Deploy"))
    caller = ApprovalCaller("reviewer@test", None, None)
    memory.calls.clear()
    result = operation.decide_approval(memory.workspace_row, initial["id"], caller, ApprovalDecision(first, None))
    assert result.approval["status"] == status
    effects = ["open", "lock", "actor", "flush", "event credential",
               ("stage", "agent", "Current Name"), "resume", "flush", ("commit", (status,))]
    if first is DecisionKind.APPROVE:
        effects.append(("delivery", True))
    assert memory.calls == effects
    wake = memory.messages[-1]
    assert wake.metadata["target_agents"] == ["agent"]
    assert wake.payload["approval"]["status"] == status
    assert memory.records[0].resolution_event_id == wake.id
    memory.calls.clear()
    with pytest.raises(ApprovalRefused, match=f"Approval is already {status}") as error:
        operation.decide_approval(memory.workspace_row, initial["id"], caller, ApprovalDecision(second, None))
    assert error.value.status == 400
    assert memory.calls == ["open", "lock", "rollback"]


@pytest.mark.parametrize("actor,requirements,assignee,message", [
    (None, {}, None, "Sign in as a workspace member to resolve approvals"),
    (DecisionActor("member@test", "Member", "member"), {"members": ["other@test"]}, None,
     "Only the reviewers required by the policy may resolve this request"),
    (DecisionActor("reviewer@test", "Admin", "admin"), {"owner_only": True}, "other@test",
     "This request is addressed to other@test; only they or an admin may resolve it"),
    (DecisionActor("viewer@test", "Viewer", "viewer"), {}, None,
     "This action requires admin approval; your role is viewer"),
])
def test_refused_reviewer_cannot_stage_a_decision(approvals, actor, requirements, assignee, message):
    memory, operation = approvals
    initial = operation.request_approval(memory.workspace_row, ActionApproval("task:review", "agent", "deploy", "Deploy"))
    row = memory.records[0]
    row.policy_requirements, row.assignee_email = requirements, assignee
    memory.actor = actor
    memory.calls.clear()
    with pytest.raises(ApprovalRefused) as result:
        operation.decide_approval(memory.workspace_row, initial["id"], ApprovalCaller(None, None, None),
                                  ApprovalDecision(DecisionKind.APPROVE, None))
    assert (result.value.status, str(result.value)) == (403, message)
    assert (row.status, row.resolution_event_id) == ("pending", None)
    assert memory.calls == ["open", "lock", "actor", "rollback"]


def test_refused_unpinned_card_and_expiry_keep_existing_commit_boundaries(approvals):
    memory, operation = approvals
    memory.accepted = False
    first = operation.request_approval(memory.workspace_row, ActionApproval("task:review", "agent", "deploy", "Deploy"))
    second = operation.request_approval(memory.workspace_row, ActionApproval("task:review", "agent", "deploy", "Deploy again"))
    assert memory.calls.count(("commit", ("pending", "pending"))) == 1
    memory.calls.clear()
    memory.accepted = True
    staged_before = len(memory.messages)
    expired = operation.expire_approvals(datetime.now(timezone.utc) + timedelta(days=2))
    assert expired == [first["id"], second["id"]]
    assert memory.calls == ["open", "flush", "event credential", ("stage", None, None), ("commit", ("expired", "expired")),
                            "event credential", ("stage", None, None), ("commit", ("expired", "expired")),
                            ("commit", ("expired", "expired"))]
    assert memory.task_row.status == "need_input"
    assert all(row.resolution_event_id is None for row in memory.records)
    assert [notice.metadata["target_agents"] for notice in memory.messages[staged_before:]] == [["agent"], ["agent"]]


def test_policy_refuses_the_first_invalid_rule_before_looking_up_later_members():
    reads = []
    rules = [PolicyRule("custom:invalid", "owner", " "), PolicyRule("custom:review", "member", "Review", "reviewer@test")]
    with pytest.raises(ApprovalRefused, match="description of 1–1000 characters"):
        validate_rules(rules, reads.append)
    assert reads == []


@pytest.mark.parametrize(("rules", "message"), [
    pytest.param([PolicyRule("custom:blank", "owner", " ")], "Custom policies need a description", id="blank"),
    pytest.param([PolicyRule("custom:long", "admin", "x" * 1001)], "Custom policies need a description", id="too-long"),
    pytest.param([PolicyRule("not-real", "owner")], "Unknown action kind", id="unknown-kind"),
    pytest.param([PolicyRule("custom:duplicate", "admin", "Something")] * 2,
                 "Policy identifiers must be unique", id="duplicate"),
    pytest.param([PolicyRule(f"custom:{i}", "admin", "Something") for i in range(21)],
                 "At most 20 custom policies are supported", id="twenty-one"),
])
def test_policy_replacement_refuses_invalid_rules_without_saving(approvals, rules, message):
    memory, operation = approvals
    memory.may_edit = True
    previous = [{"kind": "deploy", "policy": "admin"}]
    memory.rules = previous

    with pytest.raises(ApprovalRefused, match=message) as error:
        operation.replace_policy(memory.workspace_row, "*", rules, WorkspaceCredentials(None, None))

    assert error.value.status == 400
    assert memory.rules == previous
    assert not any(call[0] == "policy" for call in memory.calls if isinstance(call, tuple))


@pytest.mark.parametrize(("email", "role"), [(None, None), ("missing@test", None), ("viewer@test", "viewer")])
def test_specific_member_policy_requires_an_eligible_workspace_member(approvals, email, role, monkeypatch):
    memory, operation = approvals
    memory.may_edit = True
    lookup = []

    def reviewer_role(workspace, selected):
        lookup.append((workspace, selected))
        return role

    monkeypatch.setattr(memory, "reviewer_role", reviewer_role)
    rule = PolicyRule("custom:review", "member", "Deploy app", email)
    with pytest.raises(ApprovalRefused, match="Choose a current workspace member who can approve") as error:
        operation.replace_policy(memory.workspace_row, "*", [rule], WorkspaceCredentials(None, None))
    assert error.value.status == 400
    assert lookup == [("workspace", email)]
    assert memory.rules == []


@pytest.mark.parametrize(("policy", "matches", "expected", "retains_safeguard"), [
    pytest.param("block", {}, "rejected", True, id="missing"),
    pytest.param("block", {"0": "uncertain"}, "rejected", True, id="uncertain"),
    pytest.param("block", {"0": "invalid"}, "rejected", True, id="invalid"),
    pytest.param("block", {"0": "no_match"}, "approved", False, id="block-does-not-match"),
    pytest.param("allow", {"0": "match"}, "approved", False, id="allow-matches"),
    pytest.param("allow", {"0": "uncertain"}, "approved", True, id="allow-uncertain"),
    pytest.param("allow", {"0": "no_match"}, "approved", False, id="allow-does-not-match"),
])
def test_custom_policy_only_applies_a_possible_match(approvals, policy, matches, expected, retains_safeguard):
    memory, operation = approvals
    memory.may_edit = True
    condition = "Sharing customer data"
    rule = PolicyRule("custom:sensitive", policy, condition)
    saved = operation.replace_policy(memory.workspace_row, "*", [rule], WorkspaceCredentials(None, None))
    assert saved["saved"] == [{"kind": rule.kind, "policy": policy, "description": condition}]
    memory.matches = matches

    result = operation.request_approval(
        memory.workspace_row, ActionApproval("task:review", "agent", "repo_read", "Read documentation"),
    )

    assert result["status"] == expected
    assert ("safeguard retained" in (result["note"] or "")) is retains_safeguard
