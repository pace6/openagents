"""Workspace credential, membership and commit boundaries at the SW P1 baseline."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import config
from app.firebase_auth import mint_workspace_session
from app.models import (
    Channel, ChannelHumanMember, Node, NodePairingCode, User, Workspace, WorkspaceCollaborator, WorkspaceInvite,
    WorkspaceMembership,
)
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401
from tests.sw_characterization_helpers import requests_wait_in_order
from tests.test_approval_characterization_postgres import reject_write


def unclaimed_workspace(db, name):
    space = Workspace(name=name, slug=name, password_hash=f"{name}-token", legacy_machine_access=True)
    db.add(space)
    db.flush()
    fixture = {"id": space.id, "token": space.password_hash}
    db.commit()
    return fixture


def test_signed_identity_takes_precedence_in_workspace_me(client, workspace, sign_in):
    """characterization; split in P2–P4."""
    viewer = sign_in(workspace, "credential-viewer", "viewer")
    token = machine(workspace)
    url = f"/v1/workspaces/{workspace['id']}/me"

    assert saved(client.get(url, headers={**token, **viewer})) == {
        "email": "credential-viewer@issue.test", "displayName": "Credential-Viewer", "avatarUrl": None,
        "authenticated": True, "role": "viewer", "tokenAccess": True, "effectiveRole": "viewer",
    }
    invalid = client.get(url, headers={**token, "Authorization": "Bearer rejected-sign-in"})
    assert invalid.status_code == 401
    assert saved(client.get(url, headers=token))["effectiveRole"] == "owner"
    repeated = saved(client.get(url, headers={**token, "Authorization": f"Bearer {workspace['token']}"}))
    assert repeated["authenticated"] is False and repeated["tokenAccess"] is True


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


def test_team_delete_leaves_legacy_role_until_account_backfill(client, db, workspace, sign_in):
    """characterization; split in P2–P4."""
    owner = sign_in(workspace, "team-owner", "owner")
    viewer = sign_in(workspace, "legacy-collaborator", "viewer")
    email = "legacy-collaborator@issue.test"
    db.add(WorkspaceCollaborator(workspace_id=workspace["id"], email=email, role="editor"))
    db.commit()
    base = f"/v1/workspaces/{workspace['id']}"
    assert saved(client.get(f"{base}/me", headers=viewer))["role"] == "viewer"

    assert saved(client.delete(f"{base}/team/{email}", headers=owner)) == {"email": email, "removed": True}
    with Session(db.get_bind()) as reader:
        user_id = reader.scalar(select(User.id).where(User.email == email))
        assert reader.get(WorkspaceMembership, (workspace["id"], user_id)) is None
        assert reader.scalar(select(WorkspaceCollaborator.role).where(
            WorkspaceCollaborator.workspace_id == workspace["id"], WorkspaceCollaborator.email == email,
        )) == "editor"
    assert saved(client.get(f"{base}/me", headers=viewer))["role"] == "member"
    with Session(db.get_bind()) as reader:
        assert reader.get(WorkspaceMembership, (workspace["id"], user_id)) is None

    assert client.get("/v1/account/workspaces", headers=viewer).status_code == 200
    with Session(db.get_bind()) as reader:
        membership = reader.get(WorkspaceMembership, (workspace["id"], user_id))
        assert membership.role == "member"
        created = membership.created_at

    assert client.get("/v1/account/workspaces", headers=viewer).status_code == 200
    with Session(db.get_bind()) as reader:
        assert reader.get(WorkspaceMembership, (workspace["id"], user_id)).created_at == created


def test_team_patch_and_delete_protect_last_owner_while_post_updates_the_existing_row(client, db, sign_in):
    """characterization; split in P2–P4."""
    workspace = unclaimed_workspace(db, "team-parity")
    owner = sign_in(workspace, "sole-owner", "owner")
    email = "sole-owner@issue.test"
    route = f"/v1/workspaces/{workspace['id']}/team"
    patch = client.patch(f"{route}/{email}", headers=owner, json={"role": "viewer"})
    delete = client.delete(f"{route}/{email}", headers=owner)
    assert patch.status_code == 400 and patch.json()["message"] == "Cannot demote the last owner"
    assert delete.status_code == 400 and delete.json()["message"] == "Cannot remove the last owner"

    assert saved(client.post(route, headers=owner, json={"email": email, "role": "viewer"})) == {
        "email": email, "role": "viewer",
    }
    with Session(db.get_bind()) as reader:
        user_id = reader.scalar(select(User.id).where(User.email == email))
        assert reader.get(WorkspaceMembership, (workspace["id"], user_id)).role == "viewer"


def test_concurrent_claim_waits_for_the_workspace_and_keeps_the_first_owner(client, db, pg, sign_in):
    """characterization; split in P2–P4."""
    workspace = unclaimed_workspace(db, "claim-race")
    owner = sign_in(workspace, "claim-first", "viewer")
    contender = sign_in(workspace, "claim-second", "viewer")
    db.add(Node(workspace_id=workspace["id"], node_key="old-node"))
    db.commit()

    url = f"/v1/workspaces/{workspace['id']}/claim"

    def claim(headers):
        with TestClient(client.app) as request:
            return request.post(url, headers={**machine(workspace), **headers})

    first, second = requests_wait_in_order(
        pg, ("FROM workspaces", "FOR UPDATE"), lambda: claim(owner), lambda: claim(contender),
    )
    assert first.status_code == 200
    assert second.status_code == 403
    assert second.json()["message"] == "Workspace already claimed by another user"

    with Session(pg) as reader:
        space = reader.get(Workspace, workspace["id"])
        assert (space.creator_email, space.legacy_machine_access) == ("claim-first@issue.test", False)
        owners = reader.scalars(select(User.email).join(WorkspaceMembership, WorkspaceMembership.user_id == User.id)
                                .where(WorkspaceMembership.workspace_id == space.id,
                                       WorkspaceMembership.role == "owner")).all()
        assert owners == ["claim-first@issue.test"]
        node = reader.scalar(select(Node).where(Node.workspace_id == space.id, Node.node_key == "old-node"))
        assert node.owner_email == "claim-first@issue.test"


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


def test_settings_check_signed_role_and_refresh_realtime_after_commit(client, db, pg, workspace, sign_in, monkeypatch):
    """characterization; split in P2–P4."""
    from app.services import agent_stream

    owner = sign_in(workspace, "settings-owner", "owner")
    viewer = sign_in(workspace, "settings-viewer", "viewer")
    row = db.get(Workspace, workspace["id"])
    row.settings = {"realtime_stream": False, "browserfabric_api_key": "fixture-private-value"}
    db.commit()
    forget = agent_stream.forget_workspace_settings
    refreshed = []

    def observe_refresh(workspace_id):
        with Session(pg) as observer:
            refreshed.append(observer.get(Workspace, workspace_id).settings["realtime_stream"])
        forget(workspace_id)

    monkeypatch.setattr(agent_stream, "forget_workspace_settings", observe_refresh)
    path = f"/v1/workspaces/{workspace['id']}"
    change = {"settings": {"realtime_stream": True}}
    assert client.get("/v1/model-access", params={"network": workspace["id"]}, headers=viewer).status_code == 200
    assert client.patch(path, json=change, headers=viewer).status_code == 403
    assert refreshed == []

    updated = saved(client.patch(path, json=change, headers=owner))
    assert updated["settings"]["realtime_stream"] is agent_stream.live_stream_enabled()
    assert "browserfabric_api_key" not in updated["settings"]
    assert refreshed == [True]
    with Session(pg) as observer:
        assert observer.get(Workspace, workspace["id"]).settings["browserfabric_api_key"] == "fixture-private-value"


def test_bound_invite_is_saved_before_mail_and_consumed_only_by_the_matching_person(
    client, db, pg, workspace, sign_in, monkeypatch,
):
    """characterization; split in P2–P4."""
    from app.services import email as invitation_email

    owner = sign_in(workspace, "invite-owner", "owner")
    invitee = sign_in(workspace, "bound-invitee", "viewer")
    other = sign_in(workspace, "different-person", "viewer")
    email = "bound-invitee@issue.test"
    room = Channel(workspace_id=workspace["id"], name="invited-room", title="Invite target",
                   visibility="private", owner_email="invite-owner@issue.test")
    db.add(room)
    db.flush()
    room_id = room.id
    db.commit()
    sent = []

    def observe_delivery(*_args, **_kwargs):
        with Session(pg) as observer:
            row = observer.scalars(select(WorkspaceInvite).where(
                WorkspaceInvite.workspace_id == workspace["id"], WorkspaceInvite.email == email,
            )).one()
            sent.append((row.id, row.target_id, row.accepted_at))
        return True

    monkeypatch.setattr(invitation_email, "send_invite_email", observe_delivery)
    invitation = saved(client.post(f"/v1/workspaces/{workspace['id']}/invites", headers=owner, json={
        "email": email, "role": "member", "target_kind": "channel", "target_id": room.name,
    }))
    assert sent == [(invitation["inviteId"], room.name, None)]
    token = invitation["url"].rsplit("/", 1)[1]
    path = f"/v1/invites/{token}/accept"

    assert client.post(path, headers=other).status_code == 403
    with Session(pg) as observer:
        assert observer.get(WorkspaceInvite, invitation["inviteId"]).accepted_at is None
        assert observer.get(ChannelHumanMember, (room_id, email)) is None

    assert saved(client.post(path, headers=invitee))["role"] == "member"
    assert client.post(path, headers=invitee).status_code == 400
    with Session(pg) as observer:
        receipt = observer.get(WorkspaceInvite, invitation["inviteId"])
        user = observer.scalar(select(User.id).where(User.email == email))
        assert receipt.accepted_by == email and receipt.accepted_at is not None
        assert observer.get(WorkspaceMembership, (workspace["id"], user)).role == "member"
        assert observer.get(ChannelHumanMember, (room_id, email)) is not None
