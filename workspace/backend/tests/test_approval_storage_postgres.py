"""Approval driven-port contracts against PostgreSQL."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.business.access import ApprovalCaller, WorkspaceCredentials
from app.infrastructure.postgres.access import PostgresSharedEventAccess, PostgresWorkspaceAccess
from app.business.approvals import ActionApproval
from app.infrastructure.postgres.approvals import PostgresApprovalAccess, PostgresApprovalPolicies, PostgresApprovals
from app.infrastructure.postgres.conversations import open_read_scope
from app.models import ApprovalPolicy, ApprovalRequest, Node, User, Workspace, WorkspaceMembership
from tests.postgres_helpers import pg  # noqa: F401


def test_create_stores_an_auto_approved_request(db):
    """Approvals.create commits the status supplied by the operation."""
    workspace = Workspace(name="Approvals")
    db.add(workspace)
    db.commit()
    wid = workspace.id

    with open_read_scope(db, wid):
        PostgresApprovals().create(wid, ActionApproval(
            "general", "agent-alpha", "repo_read", "Send incident note to 38 customers",
        ), {"status": "approved"})
        db.commit()

    with Session(db.get_bind()) as reader:
        statuses = reader.scalars(select(ApprovalRequest.status).where(ApprovalRequest.workspace_id == wid)).all()
    assert statuses == ["approved"]

@pytest.mark.parametrize("requires_login", [True, False], ids=["enforced", "legacy"])
def test_workspace_token_is_a_decision_actor_only_on_legacy_workspaces(db, requires_login):
    """LockedDecisionAccess.decision_actor resolves the Workspace token according to the login gate."""
    workspace = Workspace(name="Approvals", password_hash="workspace-token", require_login=requires_login)
    db.add(workspace)
    db.commit()

    with open_read_scope(db, workspace.id):
        actor = PostgresWorkspaceAccess().decision_actor(workspace, ApprovalCaller(None, None, "workspace-token"))
    if requires_login:
        assert actor is None
    else:
        assert actor.id == "token" and actor.role == "owner"

def test_reviewer_role_resolves_only_current_workspace_members(db):
    """ApprovalAccess.reviewer_role distinguishes a current viewer from a missing reviewer."""
    primary = Workspace(name="Review")
    elsewhere = Workspace(name="Elsewhere")
    viewer = User(email="vic@acme.test")
    outside = User(email="missing@acme.test")
    db.add_all([primary, elsewhere, viewer, outside])
    db.flush()
    db.add_all([
        WorkspaceMembership(workspace_id=primary.id, user_id=viewer.id, role="viewer"),
        WorkspaceMembership(workspace_id=elsewhere.id, user_id=outside.id, role="member"),
    ])
    db.commit()

    with open_read_scope(db, primary.id):
        access = PostgresApprovalAccess()
        assert access.reviewer_role(primary.id, "vic@acme.test") == "viewer"
        assert access.reviewer_role(primary.id, "missing@acme.test") is None

def test_replace_persists_workspace_and_distinct_room_policy(db):
    """ApprovalPolicies.replace preserves the committed Workspace and room scopes."""
    workspace = Workspace(name="Approvals")
    db.add(workspace)
    db.commit()
    wid = workspace.id
    workspace_rules = [{"kind": "external_send", "policy": "allow"}]
    room_rules = [{"kind": "external_send", "policy": "block"}]

    with open_read_scope(db, wid):
        policies = PostgresApprovalPolicies()
        policies.replace(wid, "*", workspace_rules, "policy-admin@issue.test")
        policies.replace(wid, "stricter-policy", room_rules, "policy-admin@issue.test")
        db.commit()

    with Session(db.get_bind()) as reader:
        saved = reader.scalars(select(ApprovalPolicy).where(ApprovalPolicy.workspace_id == wid)).all()
        assert {row.channel_name: row.rules for row in saved} == {"*": workspace_rules, "stricter-policy": room_rules}
        assert {row.updated_by for row in saved} == {"policy-admin@issue.test"}

def test_get_returns_the_requested_approval_in_its_workspace(db):
    """Approvals.get uses the original Workspace and requested approval id."""
    workspace = Workspace(name="Review")
    elsewhere = Workspace(name="Elsewhere")
    db.add_all([workspace, elsewhere])
    db.flush()
    attributes = {
        "channel_name": "general", "requested_by": "agent-alpha", "kind": "external_send",
        "action": "Send incident note to 38 customers", "status": "pending",
    }
    db.add_all([
        ApprovalRequest(id="approval", workspace_id=workspace.id, **attributes),
        ApprovalRequest(id="elsewhere", workspace_id=elsewhere.id, **attributes),
    ])
    db.commit()

    with open_read_scope(db, workspace.id):
        row = PostgresApprovals().get(workspace.id, "approval")
        assert row.id == "approval"

def test_node_credentials_are_workspace_wide_only_when_unscoped(db):
    """WorkspaceAccess.allowed distinguishes room-scoped nodes from unscoped nodes."""
    workspace = Workspace(name="Approval", password_hash="workspace-token")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    db.add_all([
        Node(workspace_id=wid, node_key="approval-unscoped", token="approval-unscoped-token"),
        Node(workspace_id=wid, node_key="approval-scoped", token="approval-scoped-token",
             scope_channel="general", scope_agent="agent-alpha"),
    ])
    db.commit()

    with open_read_scope(db, wid):
        access = PostgresWorkspaceAccess()
        assert access.allowed(workspace, WorkspaceCredentials("approval-unscoped-token", None))
        assert not access.allowed(workspace, WorkspaceCredentials("approval-scoped-token", None))


def test_unscoped_node_cannot_become_approval_decision_actor(db):
    """LockedDecisionAccess.decision_actor accepts a real reviewer or legacy Workspace token, not a Node."""
    workspace = Workspace(name="Approval", password_hash="workspace-token")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    db.add(Node(workspace_id=wid, node_key="approval-unscoped", token="approval-unscoped-token"))
    db.commit()

    with open_read_scope(db, wid):
        actor = PostgresWorkspaceAccess().decision_actor(workspace, ApprovalCaller(None, None, "approval-unscoped-token"))
        assert actor is None


def test_enforced_workspace_with_no_token_has_no_approval_message_credential(db):
    """SharedEventAccess.message_credential cannot create a card credential without a valid secret."""
    workspace = Workspace(name="Approval", password_hash=None, require_login=True)
    db.add(workspace)
    db.commit()

    with open_read_scope(db, workspace.id):
        assert PostgresSharedEventAccess().message_credential(workspace) is None
