from types import SimpleNamespace

from app.business.access import DecisionActor, SharedMessageCredential


class MemoryApproval:
    def __init__(self):
        self.calls = []
        self.records = []
        self.workspace_row = SimpleNamespace(id="workspace")
        self.actor = DecisionActor("reviewer@test", "Current Name", "owner")
        self.owner = None
        self.rules = []
        self.channel_rules = {}
        self.matches = {}
        self.task_row = SimpleNamespace(status="in_progress")
        self.accepted = True
        self.staged = False
        self.committed = {}
        self.may_edit = False
        self.wake = None
        self.messages = []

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
        if workspace != self.workspace_row.id:
            return None
        rules = self.rules if scope == "*" else self.channel_rules.get(scope)
        return SimpleNamespace(rules=rules) if rules is not None else None

    def allowed(self, workspace, caller, *, minimum_role=None):
        self.calls.append(("workspace access", workspace.id, minimum_role))
        return self.may_edit and minimum_role == "admin"

    def reviewer_role(self, workspace, email):
        return dict(self.reviewers(workspace)).get(email)

    def policy_editor(self, caller):
        return "editor@test"

    def replace(self, workspace, scope, rules, editor):
        if scope == "*":
            self.rules = rules
        else:
            self.channel_rules[scope] = rules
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
        metadata = {"approval_id": draft.approval_id,
                    "target_agents": list(draft.targets) if draft.targets else ["__no_response__"]}
        return SimpleNamespace(id="message", source=draft.source, payload=draft.payload, metadata=metadata)

    def message_credential(self, workspace):
        assert workspace is self.workspace_row
        self.calls.append("event credential")
        return SharedMessageCredential() if self.accepted else None

    async def stage(self, workspace, message, *, pinned):
        self.calls.append(("stage", pinned, message.payload.get("sender_name")))
        self.messages.append(message)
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
        return next((row for row in self.records if row.workspace_id == workspace and row.id == approval_id), None)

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
        return self.workspace_row if workspace == self.workspace_row.id else None
