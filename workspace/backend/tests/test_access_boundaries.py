"""Wire projections from the Access entries, with the Access ports replaced."""

from types import SimpleNamespace

import pytest

from app import access
from app.boundary import access as boundary_access
from app.models import Channel, ResourceGrant, SecurityGroup, Workspace, WorkspaceMember
from tests.characterization_helpers import saved
from tests.fakes.access import MemoryBrowserExplain, MemoryDirectoryAccess, MemoryGroupAccess, MemoryWorkspaceAccess


@pytest.fixture
def access_http(db, monkeypatch):
    """Bind Access facts while seeding the Workspace still located by the handler."""
    workspace = Workspace(name="Credentials", slug="credentials", password_hash="workspace-token", require_login=True)
    db.add(workspace)
    db.commit()
    facts = MemoryWorkspaceAccess(workspace)
    monkeypatch.setattr(access, "_workspace_gate", facts.gate)
    monkeypatch.setattr(access, "_signed_role", facts.signed_role)
    monkeypatch.setattr(access, "_signed_person", facts.signed_person)
    monkeypatch.setattr(access, "_machine_token", facts.machine_token)
    return workspace, facts


def test_workspace_me_projects_the_signed_viewer_with_a_shared_token(client, access_http):
    """The signed viewer's role survives the presence of a matching token."""
    workspace, facts = access_http
    bearer = "Bearer signed-viewer"
    person = SimpleNamespace(email="credential-viewer@issue.test", display_name="Credential-Viewer", avatar_url=None)
    facts.bearer_facts[bearer] = ("viewer", person)
    result = saved(client.get(f"/v1/workspaces/{workspace.id}/me", headers={
        "Authorization": bearer, "X-Workspace-Token": workspace.password_hash,
    }))
    assert result == {
        "email": "credential-viewer@issue.test", "displayName": "Credential-Viewer", "avatarUrl": None,
        "authenticated": True, "role": "viewer", "tokenAccess": True, "effectiveRole": "viewer",
    }


def test_workspace_me_projects_the_shared_token_without_a_person(client, access_http):
    """A caller with only the shared token gets the owner-equivalent view."""
    workspace, _ = access_http
    result = saved(client.get(f"/v1/workspaces/{workspace.id}/me",
                              headers={"X-Workspace-Token": workspace.password_hash}))
    assert result["authenticated"] is False
    assert result["role"] is None
    assert result["tokenAccess"] is True
    assert result["effectiveRole"] == "owner"


def test_workspace_me_does_not_treat_a_repeated_machine_bearer_as_a_person(client, access_http):
    """The echoed machine bearer has no person and the token receipt remains true."""
    workspace, _ = access_http
    result = saved(client.get(f"/v1/workspaces/{workspace.id}/me", headers={
        "X-Workspace-Token": workspace.password_hash, "Authorization": f"Bearer {workspace.password_hash}",
    }))
    assert result["authenticated"] is False
    assert result["tokenAccess"] is True


def test_workspace_me_maps_a_credential_refusal_to_401(client, access_http):
    """The Workspace credential port's refusal is the route's 401."""
    workspace, facts = access_http
    bearer = "Bearer rejected-sign-in"
    facts.refused_credentials.add((workspace.password_hash, bearer))
    response = client.get(f"/v1/workspaces/{workspace.id}/me", headers={
        "X-Workspace-Token": workspace.password_hash, "Authorization": bearer,
    })
    assert response.status_code == 401


def test_access_explain_projects_unallocated_browser_metadata(client, access_http, monkeypatch):
    """The browser resource returned by Access supplies the wire metadata."""
    workspace, _ = access_http
    monkeypatch.setattr(boundary_access, "_reads", MemoryBrowserExplain())
    query = {"network": workspace.id, "resource_kind": "browser_context",
             "resource_id": "unallocated-browser-context", "right": "read"}
    data = saved(client.get("/v1/access/explain", params=query, headers={"Authorization": "Bearer signed-member"}))
    assert (data["resource_kind"], data["resource_id"]) == ("browser_context", query["resource_id"])
    assert data["owner"] is None and data["visibility"] == "public"


def test_token_resolve_maps_a_lookup_miss_to_the_not_found_message(client, access_http):
    """A missing machine credential is 404 with the route's original message."""
    response = client.post("/v1/token/resolve", json={"token": "invalid-token-xyz"})
    assert response.status_code == 404
    assert "Invalid or expired" in response.json()["message"]


def test_token_resolve_maps_the_found_workspace(client, access_http):
    """A machine credential that finds a Workspace returns its id, slug and name."""
    workspace, _ = access_http
    found = saved(client.post("/v1/token/resolve", json={"token": workspace.password_hash}))
    assert (found["workspace_id"], found["slug"], found["name"]) == (str(workspace.id), "credentials", "Credentials")


def test_token_resolve_requires_a_token_field(client, access_http):
    """A missing required token is a validation error."""
    assert client.post("/v1/token/resolve", json={}).status_code == 422


@pytest.mark.parametrize("visible", [True, False], ids=["visible", "hidden"])
def test_discover_serializes_only_rooms_access_shows(client, db, access_http, monkeypatch, visible):
    """The route includes or omits the room using Access's existing hidden set."""
    workspace, _ = access_http
    db.add(Channel(workspace_id=workspace.id, name="secret-2", visibility="private",
                   owner_email="mia@acme.test"))
    db.commit()
    monkeypatch.setattr(boundary_access, "_reads", MemoryDirectoryAccess(rooms=() if visible else ("secret-2",)))
    data = saved(client.get("/v1/discover", params={"network": workspace.id}))
    rooms = {row["address"] for row in data["channels"]}
    assert ("channel/secret-2" in rooms) is visible


@pytest.mark.parametrize("visible", [True, False], ids=["granted", "revoked"])
def test_discover_serializes_only_agents_access_shows(client, db, access_http, monkeypatch, visible):
    """The directory response follows Access's decision for the same agent."""
    workspace, _ = access_http
    db.add(WorkspaceMember(workspace_id=workspace.id, agent_name="deploy-bot", status="online",
                           owner_email="mia@acme.test"))
    db.commit()
    monkeypatch.setattr(boundary_access, "_reads", MemoryDirectoryAccess(agents=() if visible else ("deploy-bot",)))
    data = saved(client.get("/v1/discover", params={"network": workspace.id}))
    agents = {row["address"] for row in data["agents"]}
    assert ("openagents:deploy-bot" in agents) is visible


def test_access_mine_projects_the_viewer_and_group_grants(client, access_http, monkeypatch):
    """The mine route maps the viewer, groups and group source to the wire."""
    workspace, facts = access_http
    bearer = "Bearer signed-viewer"
    facts.bearer_facts[bearer] = ("viewer", None)
    groups = [
        SecurityGroup(id="everyone", name="Everyone", kind="everyone"),
        SecurityGroup(id="deploy", name="Deploy team", kind="custom"),
    ]
    grants = [
        ResourceGrant(resource_kind="channel", resource_id="pv-1", grantee_kind="group", grantee_id="deploy"),
        ResourceGrant(resource_kind="agent", resource_id="agent-alpha", grantee_kind="group", grantee_id="everyone"),
    ]
    monkeypatch.setattr(boundary_access, "_reads", MemoryGroupAccess(groups, grants))
    result = saved(client.get("/v1/access/mine", params={"network": workspace.id}, headers={"Authorization": bearer}))
    assert result["principal"]["email"] == "vic@acme.test" and result["principal"]["role"] == "viewer"
    assert {group["name"] for group in result["groups"]} == {"Everyone", "Deploy team"}
    targets = {(grant["resource_kind"], grant["resource_id"], grant["via"]) for grant in result["grants"]}
    assert {("channel", "pv-1", "group"), ("agent", "agent-alpha", "group")} <= targets
