"""Observable grant and group rules at the Sharing/Workspace P1 baseline."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ResourceGrant, SecurityGroup, Workspace
from tests.characterization_helpers import saved, sign_in  # noqa: F401


@pytest.mark.parametrize("entry", ["/v1/groups", "/v1/access/candidates"])
def test_group_reads_materialize_both_builtin_groups(client, db, sign_in, entry):
    """characterization; split in P2–P4."""
    space = Workspace(name="Group read", slug="group-read")
    db.add(space)
    db.flush()
    workspace = {"id": space.id}
    db.commit()
    reader = sign_in(workspace, "group-reader", "viewer")
    groups = select(SecurityGroup.kind).where(SecurityGroup.workspace_id == workspace["id"])
    with Session(db.get_bind()) as observer:
        assert observer.scalars(groups).all() == []

    query = {"network": workspace["id"]}
    if entry == "/v1/access/candidates":
        query["kinds"] = "group"
    assert client.get(entry, headers=reader, params=query).status_code == 200
    with Session(db.get_bind()) as observer:
        assert sorted(observer.scalars(groups)) == ["everyone", "guest"]


def test_group_delete_preview_counts_expired_unrevoked_grants(client, db, workspace, sign_in):
    """characterization; split in P2–P4."""
    owner = sign_in(workspace, "groups-owner", "owner")
    group = saved(client.post("/v1/groups", headers=owner, json={"network": workspace["id"], "name": "Preview"}))
    group_id = group["id"]
    expired = datetime.now(timezone.utc) - timedelta(days=1)
    db.add_all([
        ResourceGrant(id="expired", workspace_id=workspace["id"], resource_kind="channel", resource_id="former-room",
                      grantee_kind="group", grantee_id=group_id, rights=["read"], expires_at=expired),
        ResourceGrant(id="revoked", workspace_id=workspace["id"], resource_kind="channel", resource_id="other-room",
                      grantee_kind="group", grantee_id=group_id, rights=["read"], revoked_at=expired),
    ])
    db.commit()

    preview = saved(client.delete(f"/v1/groups/{group_id}", headers=owner,
                                  params={"network": workspace["id"], "dry_run": 1}))

    assert preview == {
        "id": group_id, "name": "Preview", "affected_grants": 1, "members": 0,
        "resources": [{"kind": "channel", "id": "former-room"}], "deleted": False,
    }
    with Session(db.get_bind()) as observer:
        assert observer.get(SecurityGroup, group_id) is not None
        assert observer.get(ResourceGrant, "expired").revoked_at is None
        assert observer.get(ResourceGrant, "revoked").revoked_at is not None


def test_reissued_generic_grant_keeps_the_original_ancillary_fields(client, db, workspace, sign_in):
    """characterization; split in P2–P4."""
    owner = sign_in(workspace, "grant-owner", "owner")
    group = saved(client.post("/v1/groups", headers=owner, json={"network": workspace["id"], "name": "Receives"}))
    body = {
        "network": workspace["id"], "resource_kind": "channel", "resource_id": workspace["channel"]["name"],
        "grantee_kind": "group", "grantee_id": group["id"], "rights": ["read"],
        "scope": {"label": "original"}, "budget": 5, "note": "First grant",
    }

    first = saved(client.post("/v1/grants", headers=owner, json=body))
    repeat = saved(client.post("/v1/grants", headers=owner, json={
        **body, "scope": {"label": "updated"}, "budget": 7, "note": "Later grant",
    }))

    assert first["created"] is True
    assert repeat == {**first, "created": False}
    with Session(db.get_bind()) as observer:
        grant, = observer.scalars(select(ResourceGrant).where(
            ResourceGrant.workspace_id == workspace["id"], ResourceGrant.grantee_id == group["id"],
        ))
        assert (grant.id, grant.scope, grant.budget, grant.note) == (first["id"], {"label": "original"}, 5, "First grant")


def test_access_explain_treats_a_browser_reference_as_public_metadata(client, workspace, sign_in):
    """characterization; split in P2–P4."""
    member = sign_in(workspace, "browser-explainer")
    query = {"network": workspace["id"], "resource_kind": "browser_context",
             "resource_id": "unallocated-browser-context", "right": "read"}

    result = saved(client.get("/v1/access/explain", headers=member, params=query))

    assert (result["resource_kind"], result["resource_id"]) == ("browser_context", query["resource_id"])
    assert result["owner"] is None and result["visibility"] == "public"
