from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.business.approval_policy import ApprovalRefused, PolicyRule, validate_rules
from app.business.access import ApprovalCaller, DecisionActor, WorkspaceCredentials
from app.business.approvals import (
    ActionApproval, ApprovalDecision, ApprovalOperations, DecisionKind, HeldApprovalDraft, IssueApprovalRecords,
    SpecialApprovalKind,
)
from app.business.sharing import SharingDecisionRefused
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
    pending = operation.decide_approval(memory.workspace_row, initial["id"], ApprovalCaller("reviewer@test", None, None),
                                        ApprovalDecision(DecisionKind.APPROVE, " note "))
    assert pending.approval["status"] == "pending"
    assert pending.approval["policy_requirements"]["approved_by"] == ["reviewer@test"]
    assert pending.approval["policy_requirements"]["decisions"][0]["note"] == "note"
    assert memory.calls[:3] == ["open", "lock", "actor"]
    assert memory.calls.count(("commit", ("pending",))) == 2
    assert memory.task_row.status == "need_input" and pending.wake is None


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

def test_terminal_decision_uses_current_actor_and_checks_row_before_access(approvals):
    memory, operation = approvals
    initial = operation.request_approval(memory.workspace_row, ActionApproval("task:review", "agent", "deploy", "Deploy"))
    caller = ApprovalCaller("reviewer@test", None, None)
    memory.calls.clear()
    result = operation.decide_approval(memory.workspace_row, initial["id"], caller,
                                       ApprovalDecision(DecisionKind.REJECT, None))
    assert result.approval["status"] == "rejected"
    assert memory.calls == ["open", "lock", "actor", "flush", "event credential",
                            ("stage", "agent", "Current Name"), "resume", "flush", ("commit", ("rejected",))]
    memory.calls.clear()
    with pytest.raises(ApprovalRefused, match="Approval is already rejected") as error:
        operation.decide_approval(memory.workspace_row, initial["id"], caller, ApprovalDecision(DecisionKind.APPROVE, None))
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
    expired = operation.expire_approvals(datetime.now(timezone.utc) + timedelta(days=2))
    assert expired == [first["id"], second["id"]]
    assert memory.calls == ["open", "flush", "event credential", ("stage", None, None), ("commit", ("expired", "expired")),
                            "event credential", ("stage", None, None), ("commit", ("expired", "expired")),
                            ("commit", ("expired", "expired"))]
    assert memory.task_row.status == "need_input"
    assert all(row.resolution_event_id is None for row in memory.records)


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
    pytest.param([PolicyRule("deploy", "maybe")], "policy must be one of", id="unknown-policy"),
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


@pytest.mark.parametrize(("kind", "action", "policy", "status", "role"), [
    ("deploy", "db:migrate --env prod-eu", "admin", "pending", "admin"),
    ("spend", "Buy 10k Apollo credits", "owner", "pending", "owner"),
    ("repo_read", "Clone acme/billing", "allow", "approved", None),
    ("data_delete", "DROP TABLE customers", "block", "rejected", None),
], ids=["admin", "owner", "allow", "block"])
def test_request_applies_the_saved_legacy_policy(approvals, kind, action, policy, status, role):
    memory, operation = approvals
    memory.rules = [{"kind": kind, "policy": policy}]
    result = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", kind, action,
    ))

    assert result["status"] == status
    if role is not None:
        assert result["required_role"] == role
    if status != "pending":
        assert result["resolved_by"] == "policy"
    if policy == "allow":
        assert any(card.payload["message_type"] == "approval" for card in memory.prepared_messages)
        assert not any(isinstance(call, tuple) and call[0] == "notification" for call in memory.calls)
    if policy == "block":
        assert "policy" in result["note"].lower()


def test_team_bot_without_saved_rules_waits_for_an_admin_until_its_deadline(approvals):
    memory, operation = approvals
    result = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "deploy", "Send incident note to 38 customers",
    ))

    assert (result["status"], result["required_role"]) == ("pending", "admin")
    assert result["expires_at"]


def test_read_without_a_saved_rule_is_approved_by_policy(approvals):
    memory, operation = approvals
    result = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "repo_read", "Send incident note to 38 customers",
    ))

    assert (result["status"], result["resolved_by"]) == ("approved", "policy")

@pytest.mark.parametrize(("kind", "action", "required", "denied", "allowed"), [
    ("external_send", "Send incident note to 38 customers", "any", "viewer", None),
    ("deploy", "Deploy 2.4 hotfix", "admin", "member", "admin"),
    ("spend", "Pay $120 for data", "owner", "admin", "owner"),
], ids=["member", "admin", "owner"])
def test_decision_requires_the_saved_role(approvals, kind, action, required, denied, allowed):
    memory, operation = approvals
    memory.rules = [{"kind": kind, "policy": required}]
    initial = operation.request_approval(memory.workspace_row, ActionApproval("general", "agent-alpha", kind, action))
    memory.actor = DecisionActor("reviewer@test", "Reviewer", denied)
    caller = ApprovalCaller("reviewer@test", None, None)
    decision = ApprovalDecision(DecisionKind.APPROVE, None)

    with pytest.raises(ApprovalRefused, match=f"requires {required} approval"):
        operation.decide_approval(memory.workspace_row, initial["id"], caller, decision)

    if allowed:
        memory.actor = DecisionActor("reviewer@test", "Reviewer", allowed)
        result = operation.decide_approval(memory.workspace_row, initial["id"], caller, decision)
        assert result.approval["status"] == "approved"
        if allowed == "admin":
            assert result.approval["resolved_by_role"] == "admin"


def test_member_rejection_prepares_a_rejection_message(approvals):
    memory, operation = approvals
    memory.rules = [{"kind": "external_send", "policy": "any"}]
    initial = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "external_send", "Send incident note to 38 customers",
    ))
    memory.actor = DecisionActor("mia@acme.test", "Mia", "member")
    receipt = operation.decide_approval(memory.workspace_row, initial["id"], ApprovalCaller("mia@acme.test", None, None),
                                        ApprovalDecision(DecisionKind.REJECT, None))

    assert receipt.approval["status"] == "rejected"
    assert "\u274c Rejected" in memory.prepared_messages[-1].payload["content"]


def test_unknown_approval_cannot_be_resolved(approvals):
    memory, operation = approvals
    with pytest.raises(ApprovalRefused, match="Approval not found") as failure:
        operation.decide_approval(memory.workspace_row, "nope", ApprovalCaller("mia@acme.test", None, None),
                                  ApprovalDecision(DecisionKind.APPROVE, None))
    assert failure.value.status == 404


def test_second_decision_refuses_an_already_approved_request(approvals):
    memory, operation = approvals
    memory.rules = [{"kind": "external_send", "policy": "any"}]
    initial = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "external_send", "Send incident note to 38 customers",
    ))
    caller = ApprovalCaller("mia@acme.test", None, None)
    operation.decide_approval(memory.workspace_row, initial["id"], caller, ApprovalDecision(DecisionKind.APPROVE, None))

    with pytest.raises(ApprovalRefused, match="already approved"):
        operation.decide_approval(memory.workspace_row, initial["id"], caller, ApprovalDecision(DecisionKind.REJECT, None))

def test_default_policy_view_has_empty_rules_and_includes_allow(approvals):
    memory, operation = approvals
    result = operation.read_policy(memory.workspace_row.id, "*")

    assert result["rules"] == result["defaults"] == []
    assert result["scope"] == "*"
    assert "allow" in result["policies"]


def test_workspace_policy_overrides_the_risky_default_roles(approvals):
    memory, operation = approvals
    memory.may_edit = True
    result = operation.replace_policy(memory.workspace_row, "*", [
        PolicyRule("repo_write", "admin"), PolicyRule("data_delete", "owner"),
    ], WorkspaceCredentials("workspace-token", None))
    rules = {row["kind"]: row for row in result["rules"]}
    assert (rules["repo_write"]["policy"], rules["repo_write"]["source"]) == ("admin", "workspace")
    assert rules["data_delete"]["policy"] == "owner"

    for kind, action, role in (("repo_write", "Open PR #12", "admin"),
                               ("data_delete", "Purge staging", "owner")):
        result = operation.request_approval(memory.workspace_row, ActionApproval("general", "agent-alpha", kind, action))
        assert (result["status"], result["required_role"]) == ("pending", role)


@pytest.mark.parametrize(("kind", "workspace_rule", "room_rule", "room", "statuses"), [
    ("deploy", "owner", "allow", "sandbox", ("pending", "approved")),
    ("external_send", "allow", "block", "stricter-policy", ("approved", "rejected")),
], ids=["room-allows", "room-blocks"])
def test_channel_policy_overrides_its_workspace_policy(approvals, kind, workspace_rule, room_rule, room, statuses):
    memory, operation = approvals
    memory.may_edit = True
    caller = WorkspaceCredentials("workspace-token", None)

    assert operation.replace_policy(memory.workspace_row, "*", [PolicyRule(kind, workspace_rule)], caller)["scope"] == "*"
    assert operation.replace_policy(memory.workspace_row, room, [PolicyRule(kind, room_rule)], caller)["scope"] == room
    original = operation.request_approval(memory.workspace_row, ActionApproval("general", "agent-alpha", kind, "Deploy"))
    override = operation.request_approval(memory.workspace_row, ActionApproval(room, "agent-alpha", kind, "Deploy"))
    assert (original["status"], override["status"]) == statuses
    view = operation.read_policy(memory.workspace_row.id, room)
    if room_rule == "allow":
        assert original["required_role"] == "owner"
        assert override["resolved_by"] == "policy"
        assert view["rules"][0]["source"] == "channel"
        assert view["channel_rules"] == [{"kind": kind, "policy": room_rule}]
    else:
        assert view["scope"] == room


def test_saved_allow_overrides_the_default_for_spend(approvals):
    memory, operation = approvals
    memory.rules = [{"kind": "spend", "policy": "allow"}]

    result = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "spend", "Send incident note to 38 customers",
    ))

    assert result["status"] == "approved"

def test_matching_owner_condition_requires_owner_even_with_an_assignee(approvals):
    memory, operation = approvals
    memory.rules = [{"kind": "custom:secrets", "description": "Reading production secrets", "policy": "owner"}]
    memory.matches = {"0": "match"}
    created = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "repo_read", "Read production credentials", assignee_email="mia@acme.test",
    ))
    assert (created["status"], created["required_role"]) == ("pending", "owner")
    assert "Reading production secrets" in created["note"]
    decision = ApprovalDecision(DecisionKind.APPROVE, None)

    for email, role in (("mia@acme.test", "member"), ("adam@acme.test", "admin")):
        memory.actor = DecisionActor(email, email, role)
        with pytest.raises(ApprovalRefused) as denied:
            operation.decide_approval(memory.workspace_row, created["id"], ApprovalCaller(email, None, None), decision)
        assert denied.value.status == 403
    memory.actor = DecisionActor("olivia@acme.test", "Olivia", "owner")
    assert operation.decide_approval(memory.workspace_row, created["id"],
                                     ApprovalCaller("olivia@acme.test", None, None), decision).approval["status"] == "approved"


def test_workspace_and_channel_conditions_both_contribute_to_the_strictest_role(approvals):
    memory, operation = approvals
    memory.rules = [{"kind": "custom:same-id", "description": "Read sensitive files", "policy": "owner"}]
    memory.channel_rules["general"] = [{"kind": "custom:same-id", "description": "Read files", "policy": "any"}]
    memory.matches = {"0": "match", "1": "match"}
    read = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "repo_read", "Send incident note to 38 customers",
    ))
    assert read["required_role"] == "owner"
    assert "Read sensitive files" in read["note"] and "Read files" in read["note"]

    delete = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "data_delete", "Send incident note to 38 customers",
    ))
    assert (delete["status"], delete["required_role"]) == ("pending", "owner")


def test_saved_team_admin_rule_still_routes_the_owned_bots_approval_to_its_owner(approvals):
    memory, operation = approvals
    memory.owner = "mia@acme.test"
    memory.rules = [{"kind": "deploy", "policy": "admin"}]
    created = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "deploy", "Send incident note to 38 customers",
    ))
    assert created["status"] == "pending"
    decision = ApprovalDecision(DecisionKind.APPROVE, None)
    memory.actor = DecisionActor("adam@acme.test", "Adam", "admin")
    with pytest.raises(ApprovalRefused) as denied:
        operation.decide_approval(memory.workspace_row, created["id"], ApprovalCaller("adam@acme.test", None, None), decision)
    assert denied.value.status == 403
    memory.actor = DecisionActor("mia@acme.test", "Mia", "member")

    resolved = operation.decide_approval(memory.workspace_row, created["id"], ApprovalCaller("mia@acme.test", None, None), decision)
    assert resolved.approval["status"] == "approved"


def test_expired_request_tells_the_original_requesting_bot(approvals):
    memory, operation = approvals
    created = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "spend", "Send incident note to 38 customers",
    ))
    memory.records[0].expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)

    assert operation.expire_approvals() == [created["id"]]
    assert memory.records[0].status == "expired"
    notice = memory.prepared_messages[-1]
    assert notice.source == "system:approvals" and "@agent-alpha" in notice.payload["content"]
    assert notice.targets == ("agent-alpha",)


def test_named_policy_normalizes_the_member_and_notifies_only_them(approvals, monkeypatch):
    memory, operation = approvals
    memory.may_edit = True
    memory.matches = {"0": "match"}
    monkeypatch.setattr(memory, "reviewer_role", lambda _workspace, email: "member" if email == "mia@acme.test" else None)
    policy = PolicyRule("custom:m", "member", "Deploy app", " MIA@acme.test ")

    result = operation.replace_policy(memory.workspace_row, "*", [policy], WorkspaceCredentials(None, None))
    assert result["saved"][0]["approver_email"] == "mia@acme.test"
    created = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "external_send", "Send incident note to 38 customers", assignee_email="adam@acme.test",
    ))
    assert (created["status"], created["assignee_email"]) == ("pending", "mia@acme.test")
    assert created["policy_requirements"]["members"] == ["mia@acme.test"]
    assert [item[1] for item in memory.calls if isinstance(item, tuple) and item[0] == "notification"] == ["mia@acme.test"]
    decision = ApprovalDecision(DecisionKind.APPROVE, None)
    for person, role in (("adam@acme.test", "admin"), ("olivia@acme.test", "owner"), ("token", "owner")):
        memory.actor = DecisionActor(person, person, role)
        with pytest.raises(ApprovalRefused) as denied:
            operation.decide_approval(memory.workspace_row, created["id"], ApprovalCaller(person, None, None), decision)
        assert denied.value.status == 403
    memory.actor = DecisionActor("mia@acme.test", "Mia", "member")
    resolved = operation.decide_approval(memory.workspace_row, created["id"], ApprovalCaller("mia@acme.test", None, None), decision)
    assert resolved.approval["status"] == "approved"


def test_uncertain_member_condition_still_allows_the_named_reviewer_to_reject(approvals):
    memory, operation = approvals
    memory.rules = [{"kind": "custom:m", "description": "Deploy app", "policy": "member", "approver_email": "mia@acme.test"}]
    created = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "external_send", "Send incident note to 38 customers",
    ))
    memory.actor = DecisionActor("mia@acme.test", "Mia", "member")
    resolved = operation.decide_approval(memory.workspace_row, created["id"], ApprovalCaller("mia@acme.test", None, None),
                                        ApprovalDecision(DecisionKind.REJECT, None))
    assert resolved.approval["status"] == "rejected"


def test_nonmatching_member_condition_does_not_pause_a_read(approvals):
    memory, operation = approvals
    memory.rules = [{"kind": "custom:m", "description": "Deploy app", "policy": "member", "approver_email": "mia@acme.test"}]
    memory.matches = {"0": "no_match"}

    created = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "repo_read", "Send incident note to 38 customers",
    ))

    assert created["status"] == "approved"
    assert created["policy_requirements"] is None


def test_owned_bot_allow_rule_requires_owners_decision_for_a_teammate(approvals):
    memory, operation = approvals
    memory.owner = "olivia@acme.test"
    memory.rules = [{"kind": "spend", "policy": "allow"}, {"kind": "data_delete", "policy": "block"}]
    teammate = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "spend", "Buy 3 seats", requester_email="mia@acme.test",
    ))
    assert (teammate["status"], teammate["assignee_email"]) == ("pending", "olivia@acme.test")
    assert teammate["policy_requirements"]["owner_only"] is True
    memory.actor = DecisionActor("adam@acme.test", "Adam", "admin")
    with pytest.raises(ApprovalRefused) as denied:
        operation.decide_approval(memory.workspace_row, teammate["id"], ApprovalCaller("adam@acme.test", None, None),
                                  ApprovalDecision(DecisionKind.APPROVE, None))
    assert denied.value.status == 403
    by_owner = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "spend", "Buy 3 seats", requester_email="olivia@acme.test",
    ))
    assert by_owner["status"] == "approved"
    blocked = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "data_delete", "Drop table", requester_email="mia@acme.test",
    ))
    assert blocked["status"] == "rejected"

def test_read_approval_returns_the_located_id_in_its_receipt(approvals, monkeypatch):
    memory, operation = approvals
    created = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "external_send", "Send incident note to 38 customers",
    ))
    row, = memory.records

    def lookup(workspace, approval_id, agent):
        assert (workspace, approval_id, agent) == (memory.workspace_row.id, created["id"], None)
        return row

    monkeypatch.setattr(memory, "get", lookup, raising=False)
    assert operation.read_approval(row.workspace_id, row.id)["id"] == row.id

def test_public_link_decision_keeps_the_original_status_until_artifact_staging_finishes(approvals, monkeypatch):
    memory, operation = approvals
    initial = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "external_send", "Create a public link",
    ))
    approval, = memory.records
    approval.kind = SpecialApprovalKind.PUBLIC_SHARE

    def stage_artifact(workspace, row, actor):
        assert workspace is memory.workspace_row and row.id == initial["id"]
        assert memory.committed[row.id] == ("pending", None)
        memory.update(row, {"resolution_event_id": "message"})

    monkeypatch.setattr(memory, "artifact", stage_artifact, raising=False)
    accepted = operation.decide_approval(memory.workspace_row, initial["id"], ApprovalCaller("reviewer@test", None, None),
                                        ApprovalDecision(DecisionKind.APPROVE, None))

    assert accepted.approval["status"] == "approved"
    assert memory.committed[initial["id"]] == ("approved", "message")

def test_unpinned_request_without_a_message_credential_keeps_its_approval_and_notice(approvals):
    memory, operation = approvals
    memory.accepted = False

    result = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "declared-agent", "external_send", "Send", assignee_email="reviewer@issue.test",
    ))

    assert result["status"] == "pending"
    assert result["request_event_id"] is not None
    assert memory.committed[result["id"]] == ("pending", None)
    assert not any(isinstance(call, tuple) and call[0] == "stage" for call in memory.calls)
    assert ("notification", "reviewer@issue.test") in memory.calls

def test_request_preserves_the_declared_bot_and_requester_and_notifies_the_assignee(approvals):
    memory, operation = approvals

    result = operation.request_approval(memory.workspace_row, ActionApproval(
        "restricted-review", "declared-agent", "external_send", "Send",
        requester_email="named-reader@issue.test", assignee_email="reviewer@issue.test",
    ))

    assert result["requested_by"] == "declared-agent"
    assert result["assignee_email"] == "reviewer@issue.test"
    assert memory.prepared_messages[0].payload["requester_email"] == "named-reader@issue.test"
    assert ("notification", "reviewer@issue.test") in memory.calls

def test_only_the_requesting_bot_reads_its_owned_approval(approvals, monkeypatch):
    memory, operation = approvals
    memory.owner = "bot-owner@issue.test"
    created = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "external_send", "Send a report",
        requester_email="caller@issue.test", include_owner_on_receipt=False,
    ))
    assert created["requested_by"] == "agent-alpha" and created["assignee_email"] == "bot-owner@issue.test"
    assert created["policy_requirements"]["owner_only"] is True
    row, = memory.records
    monkeypatch.setattr(memory, "get", lambda workspace, id, agent: row, raising=False)

    own = operation.read_approval(memory.workspace_row.id, created["id"], "agent-alpha")
    assert own["id"] == created["id"] and own["status"] == "pending"
    with pytest.raises(ApprovalRefused, match="Approval not found"):
        operation.read_approval(memory.workspace_row.id, created["id"], "agent-beta")
    outsider = ApprovalCaller("unrelated-admin@issue.test", None, None)
    memory.actor = DecisionActor("unrelated-admin@issue.test", "Admin", "admin")
    with pytest.raises(ApprovalRefused, match="This request is addressed to bot-owner@issue.test"):
        operation.decide_approval(memory.workspace_row, created["id"], outsider,
                                  ApprovalDecision(DecisionKind.APPROVE, None))
    assert memory.committed[created["id"]] == ("pending", None)


@pytest.mark.parametrize("failure", [
    SharingDecisionRefused(409, "The artifact changed after the agent asked."),
    OSError("object store failure"),
], ids=["changed-bytes", "storage"])
def test_failed_artifact_bridge_cannot_commit_an_approval(approvals, monkeypatch, failure):
    memory, operation = approvals
    created = operation.request_approval(memory.workspace_row, ActionApproval(
        "general", "agent-alpha", "external_send", "Create a public link",
    ))
    approval, = memory.records
    approval.kind = SpecialApprovalKind.PUBLIC_SHARE
    memory.calls.clear()

    def refuse(workspace, row, actor):
        raise failure

    monkeypatch.setattr(memory, "artifact", refuse, raising=False)
    with pytest.raises(type(failure)) as refused:
        operation.decide_approval(memory.workspace_row, created["id"], ApprovalCaller("reviewer@test", None, None),
                                  ApprovalDecision(DecisionKind.APPROVE, None))

    assert refused.value is failure
    assert memory.committed[created["id"]] == ("pending", None)
    assert memory.calls[-1] == "rollback"
    assert not any(isinstance(call, tuple) and call[0] == "commit" for call in memory.calls)


def test_retired_issue_room_expires_approval_without_a_resolution_message(approvals, monkeypatch):
    memory, operation = approvals
    requested = operation.request_approval(memory.workspace_row, ActionApproval(
        "issue-work-review", "agent-alpha", "external_send", "Review report",
    ))
    row, = memory.records
    memory.task_row.status = "need_input"
    memory.calls.clear()
    memory.prepared_messages.clear()
    now = datetime.now(timezone.utc)

    def in_rooms(workspace, rooms):
        assert (workspace, rooms) == (memory.workspace_row.id, ["issue-work-review"])
        return [row]

    monkeypatch.setattr(memory, "in_rooms", in_rooms, raising=False)
    IssueApprovalRecords(memory, memory, memory).expire_room_approvals(
        memory.workspace_row.id, ["issue-work-review"], now,
    )

    assert row.id == requested["id"] and (row.status, row.resolution_event_id) == ("expired", None)
    assert memory.task_row.status == "need_input" and memory.prepared_messages == []


def test_issue_approval_receipt_uses_the_current_owner(approvals):
    memory, operation = approvals
    operation.request_approval(memory.workspace_row, ActionApproval(
        "issue-work-review", "agent-alpha", "external_send", "Review report",
    ))
    approval, = memory.records
    memory.owner = "new-owner@issue.test"

    result = IssueApprovalRecords(memory, memory, memory).discussion_receipt(approval)

    assert result.id == approval.id and result.approval["owner_email"] == "new-owner@issue.test"
