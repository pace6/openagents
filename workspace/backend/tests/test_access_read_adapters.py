"""The credential and synthetic resource facts used by the Access operations."""

import pytest

from app.infrastructure.postgres.access_identity import _WorkspaceCredentials, resolve_machine_token
from app.business.access import Principal
from app.infrastructure.postgres.access_resources import groups_and_grants_for_viewer, hidden_agent_names, load_resource
from app.models import ResourceGrant, SecurityGroup, SecurityGroupMember, Workspace, WorkspaceMember


def test_repeated_machine_bearer_is_not_an_authoritative_person_credential():
    """WorkspaceCredentialFacts.uses_authoritative_bearer recognizes the echoed machine token."""
    workspace = Workspace(name="Credentials", slug="credentials", password_hash="workspace-token")
    facts = _WorkspaceCredentials(workspace, "workspace-token", "Bearer workspace-token", None)
    assert facts.uses_authoritative_bearer() is False


def test_unallocated_browser_reference_has_public_resource_metadata():
    """access_resources.load_resource returns metadata without needing a stored browser row."""
    resource = load_resource(None, "workspace-id", "browser_context", "unallocated-browser-context")
    assert (resource.kind, resource.id) == ("browser_context", "unallocated-browser-context")
    assert resource.owner is None and resource.visibility == "public"


def test_shared_token_resolves_the_matching_workspace(db):
    """access_identity.resolve_machine_token locates the Workspace for each distinct token."""
    first = Workspace(name="WS A", slug="ws-a", password_hash="a-token")
    second = Workspace(name="WS B", slug="ws-b", password_hash="b-token")
    db.add_all([first, second])
    db.commit()

    resolved_a, _ = resolve_machine_token(db, first.password_hash)
    resolved_b, _ = resolve_machine_token(db, second.password_hash)
    assert resolved_a.id == first.id
    assert resolved_b.id == second.id
    assert resolved_a.id != resolved_b.id


@pytest.mark.parametrize("token", ["invalid-token-xyz", "deleted-workspace-token"], ids=["unknown", "deleted"])
def test_machine_token_without_an_accessible_workspace_does_not_resolve(db, token):
    """access_identity.resolve_machine_token rejects unmatched and retired shared credentials."""
    space = Workspace(name="Retired", slug="retired", password_hash="deleted-workspace-token", status="deleted")
    db.add_all([space, Workspace(name="Active", slug="active-space", password_hash="active-token")])
    db.commit()
    workspace, _ = resolve_machine_token(db, token)
    assert workspace is None


def test_hidden_agent_names_reads_and_drops_the_direct_person_grant(db):
    """access_resources.hidden_agent_names reads live grants for the named viewer."""
    space = Workspace(name="Directory", slug="directory")
    db.add(space)
    db.flush()
    agent = WorkspaceMember(workspace_id=space.id, agent_name="deploy-bot", status="online",
                            owner_email="mia@acme.test")
    grant = ResourceGrant(workspace_id=space.id, resource_kind="agent", resource_id=agent.agent_name,
                          grantee_kind="human", grantee_id="vic@acme.test", rights=["read", "act"],
                          granted_by="mia@acme.test")
    db.add_all([agent, grant])
    db.commit()
    viewer = Principal("human", email="vic@acme.test", role="viewer", workspace_id=space.id)
    assert "deploy-bot" not in hidden_agent_names(db, space.id, viewer)
    grant.revoked_at = grant.created_at
    db.commit()
    assert "deploy-bot" in hidden_agent_names(db, space.id, viewer)


def test_viewer_receives_its_custom_and_everyone_groups_with_their_grants(db):
    """access_resources.groups_and_grants_for_viewer selects the viewer's groups and grants."""
    space = Workspace(name="Grant view", slug="grant-view")
    db.add(space)
    db.flush()
    everyone = SecurityGroup(workspace_id=space.id, name="Everyone", slug="everyone", kind="everyone")
    deploy = SecurityGroup(workspace_id=space.id, name="Deploy team", slug="deploy-team", kind="custom")
    db.add_all([everyone, deploy])
    db.flush()
    db.add_all([
        SecurityGroupMember(group_id=deploy.id, principal_kind="human", principal_id="vic@acme.test"),
        ResourceGrant(workspace_id=space.id, resource_kind="channel", resource_id="pv-1",
                      grantee_kind="group", grantee_id=deploy.id, rights=["read"]),
        ResourceGrant(workspace_id=space.id, resource_kind="agent", resource_id="agent-alpha",
                      grantee_kind="group", grantee_id=everyone.id, rights=["act"]),
    ])
    db.commit()
    viewer = Principal("human", email="vic@acme.test", role="viewer", workspace_id=space.id)
    groups, grants = groups_and_grants_for_viewer(db, space.id, viewer)
    assert {group.name for group in groups} == {"Everyone", "Deploy team"}
    targets = {(grant.resource_kind, grant.resource_id, grant.grantee_kind) for grant in grants}
    assert {("channel", "pv-1", "group"), ("agent", "agent-alpha", "group")} <= targets
