from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.business.approval_policy import ApprovalRefused, PolicyRule, validate_rules
from app.business.access import ApprovalCaller, DecisionActor, SharedMessageCredential, WorkspaceCredentials
from app.business.approvals import (
    ActionApproval, ApprovalDecision, ApprovalOperations, DecisionKind, HeldApprovalDraft, SpecialApprovalKind,
)


class MemoryApproval:
    def __init__(self):
        self.calls = []
        self.records = []
        self.workspace_row = SimpleNamespace(id="workspace")
        self.actor = DecisionActor("reviewer@test", "Current Name", "owner")
        self.owner = None
        self.rules = []
        self.matches = {}
        self.task_row = SimpleNamespace(status="in_progress")
        self.accepted = True
        self.staged = False
        self.committed = {}
        self.may_edit = False
        self.wake = None

    def open(self):
        self.calls.append("open")

    def write(self):
        self.staged = True

    def commit(self):
        assert self.staged
        self.staged = False
        self.committed = {row.id: (row.status, row.resolution_event_id) for row in self.records}
        self.calls.append(("commit", tuple(row.status for row in self.records)))

    def rollback(self):
        self.staged = False
        self.calls.append("rollback")

    def read(self, workspace, scope):
        return SimpleNamespace(rules=self.rules if scope == "*" else [])

    def allowed(self, workspace, caller, *, minimum_role=None):
        self.calls.append(("workspace access", workspace.id, minimum_role))
        return self.may_edit and minimum_role == "admin"

    def reviewer_role(self, workspace, email):
        return dict(self.reviewers(workspace)).get(email)

    def policy_editor(self, caller):
        return "editor@test"

    def replace(self, workspace, scope, rules, editor):
        self.rules = rules
        self.calls.append(("policy", workspace, scope, editor))
        return self.read(workspace, scope)

    def match(self, conditions, action, details):
        return self.matches

    def agent_owner(self, workspace, agent):
        return self.owner

    def reviewers(self, workspace):
        return [("reviewer@test", "owner"), ("member@test", "member")]

    def create(self, workspace, request, values):
        fields = dict(id=f"approval-{len(self.records)}", workspace_id=workspace, channel_name=request.room,
                      requested_by=request.agent, kind=request.kind, action=request.action, details=request.details,
                      risk=request.risk, resolved_by=None, resolved_by_role=None, resolution_event_id=None,
                      request_event_id=None, resolved_at=None, expires_at=None, created_at=None)
        row = SimpleNamespace(**{**fields, **values})
        self.records.append(row)
        self.calls.append("request")
        return row

    def update(self, row, change):
        vars(row).update(change)

    def flush(self):
        self.calls.append("flush")

    def prepare(self, workspace, draft):
        assert workspace is self.workspace_row
        return SimpleNamespace(id="message", payload=draft.payload)

    def message_credential(self, workspace):
        assert workspace is self.workspace_row
        self.calls.append("event credential")
        return SharedMessageCredential() if self.accepted else None

    async def stage(self, workspace, message, *, pinned):
        self.calls.append(("stage", pinned, message.payload.get("sender_name")))
        return True

    def refused(self, workspace):
        self.calls.append("refused")

    def task(self, workspace, room):
        return self.task_row

    def park(self, task):
        task.status = "need_input"
        self.calls.append("park")

    def unpark(self, task):
        task.status = "in_progress"
        self.calls.append("resume")

    def notify(self, workspace, draft):
        self.calls.append(("notification", draft.recipient_email))

    def lock(self, workspace, approval_id):
        self.calls.append("lock")
        return next((row for row in self.records if row.id == approval_id), None)

    def decision_actor(self, workspace, caller):
        self.calls.append("actor")
        return self.actor

    def decision_delivery(self, approval, hosted_only):
        self.calls.append(("delivery", hosted_only))
        assert self.committed.get(approval.id) == (approval.status, approval.resolution_event_id)
        return self.wake

    def due(self, cutoff):
        return [row for row in self.records if row.expires_at is not None
                and row.expires_at <= cutoff and row.status == "pending"]

    def workspace(self, workspace):
        return self.workspace_row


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
