"""Workspace credential, membership and commit boundaries at the SW P1 baseline."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import config
from app.firebase_auth import mint_workspace_session
from app.models import Node, NodePairingCode, User, Workspace, WorkspaceCollaborator, WorkspaceMembership
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_approval_characterization_postgres import reject_write


def test_first_sign_in_rolls_back_with_workspace_provisioning_then_leaves_presence_separate(
    client, pg, monkeypatch,
):
    """characterization; split in P2–P4."""
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "characterization-session-secret-32-bytes")
    email = "fresh-login@issue.test"
    token, _ = mint_workspace_session({"email": email, "display_name": "Fresh Login", "email_verified": True})
    headers = {"Authorization": f"Bearer {token}"}
    path = "/v1/account/workspaces"
    with reject_write(pg, "workspaces", "NEW.creator_email = 'fresh-login@issue.test'"), TestClient(
        client.app, raise_server_exceptions=False,
    ) as broken:
        assert broken.get(path, headers=headers).status_code == 500

    with Session(pg) as observer:
        assert observer.scalar(select(User).where(User.email == email)) is None
        assert observer.scalar(select(Workspace).where(Workspace.creator_email == email)) is None

    first, = saved(client.get(path, headers=headers))
    again, = saved(client.get(path, headers=headers))
    workspace_id = first["workspaceId"]
    assert first["role"] == again["role"] == "owner"
    assert again["workspaceId"] == workspace_id
    assert (first["justCreated"], again["justCreated"]) == (True, False)
    with Session(pg) as observer:
        person = observer.scalar(select(User).where(User.email == email))
        assert observer.get(WorkspaceMembership, (workspace_id, person.id)).role == "owner"
        assert observer.scalar(select(WorkspaceCollaborator).where(
            WorkspaceCollaborator.workspace_id == workspace_id, WorkspaceCollaborator.email == email,
        )) is None

    response = saved(client.post(f"/v1/workspaces/{workspace_id}/presence", headers=headers, json={
        "senderEmail": email, "senderDisplayName": "Fresh Login",
    }))
    assert response["email"] == email
    with Session(pg) as observer:
        person = observer.scalar(select(User).where(User.email == email))
        assert observer.get(WorkspaceMembership, (workspace_id, person.id)).role == "owner"
        assert observer.scalar(select(WorkspaceCollaborator).where(
            WorkspaceCollaborator.workspace_id == workspace_id, WorkspaceCollaborator.email == email,
        )) is not None


@pytest.mark.parametrize("checkpoint", ["code", "token"])
def test_pairing_write_failure_preserves_its_first_commit_only_when_completed(client, workspace, sign_in, pg, checkpoint):
    """characterization; split in P2–P4."""
    member = sign_in(workspace, "pair-member")
    code = saved(client.post(f"/v1/workspaces/{workspace['id']}/pairing-codes", headers=member, json={}))["code"]
    device = {"code": code, "node_key": "new-pairing", "name": "Pairing test"}
    table, condition = (
        ("node_pairing_codes", "OLD.redeemed_at IS NULL AND NEW.redeemed_at IS NOT NULL")
        if checkpoint == "code" else ("nodes", "OLD.token IS NULL AND NEW.token IS NOT NULL")
    )
    with reject_write(pg, table, condition, operation="UPDATE"), TestClient(client.app, raise_server_exceptions=False) as broken:
        assert broken.post("/v1/nodes/redeem", json=device).status_code == 500

    with Session(pg) as reader:
        pairing = reader.scalars(select(NodePairingCode).where(NodePairingCode.workspace_id == workspace["id"])).one()
        node = reader.scalar(select(Node).where(Node.workspace_id == workspace["id"], Node.node_key == "new-pairing"))
        if checkpoint == "code":
            assert pairing.redeemed_at is None and pairing.node_id is None and node is None
        else:
            assert pairing.redeemed_at is not None and pairing.node_id == node.id
            assert node.owner_email == "pair-member@issue.test" and node.token is None

    retry = client.post("/v1/nodes/redeem", json=device)
    if checkpoint == "code":
        assert saved(retry)["token"]
    else:
        assert retry.status_code == 409
        assert retry.json()["message"] == "Pairing code already used"
