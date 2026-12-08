"""Approval's public-link HTTP cases against the fake PublicShare driving port."""

from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from app.boundary import public_shares as boundary
from app.business.public_shares import FileArtifact, LocatedArtifact, PublicSharePort, PublicShareRefused
from app.models import Workspace
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.test_notification_boundaries import inbox_workspace  # noqa: F401


@pytest.fixture
def share_port(monkeypatch):
    operation = Mock(spec=PublicSharePort)
    monkeypatch.setattr(boundary, "_operations", operation)
    monkeypatch.setattr(boundary, "_open_scope", lambda *args, **kwargs: nullcontext())
    return operation


@pytest.mark.parametrize(("method", "operation"), [
    ("GET", "read_public_share"), ("POST", "publish_public_share"), ("DELETE", "revoke_public_share"),
])
def test_link_route_keeps_locator_errors_ahead_of_credentials(client, db, inbox_workspace, share_port, method, operation):
    workspace_id = inbox_workspace["id"]
    protected = db.get(Workspace, workspace_id)
    artifact = FileArtifact("file", workspace_id, "active", "report.txt", "text/plain", 6, "object",
                            "public", "human:file-owner@issue.test", None, None)
    located = LocatedArtifact(protected, artifact)

    def send(headers, **changes):
        fields = {"network": workspace_id, "kind": "file", "id": "file"} | changes
        payload = {"json": fields} if method == "POST" else {"params": fields}
        return client.request(method, "/v1/public-shares", headers=headers, **payload)

    invalid = {"X-Workspace-Token": "invalid-credential"}
    for status, detail, fields in (
        (400, "kind must be file or knowledge", {"network": "absent", "kind": "other"}),
        (404, "Not found", {"network": "absent"}),
        (404, "Not found", {"id": "absent"}),
    ):
        share_port.locate.reset_mock()
        share_port.locate.side_effect = PublicShareRefused(status, detail)
        response = send(invalid, **fields)
        assert response.status_code == status and response.json()["message"] == detail
        share_port.locate.assert_called_once_with(fields.get("network", workspace_id), fields.get("kind", "file"),
                                                  fields.get("id", "file"))
    share_port.locate.side_effect = None
    share_port.locate.return_value = located
    denied = send(invalid)
    assert denied.status_code == 401 and denied.json()["message"] == "Invalid workspace credentials"
    getattr(share_port, operation).assert_not_called()


@pytest.mark.parametrize(("method", "operation"), [
    ("GET", "read_public_share"), ("POST", "publish_public_share"), ("DELETE", "revoke_public_share"),
])
def test_link_route_forwards_artifact_refusal(client, db, inbox_workspace, share_port, sign_in, method, operation):
    workspace_id = inbox_workspace["id"]
    workspace = db.get(Workspace, workspace_id)
    artifact = FileArtifact("file", workspace_id, "active", "report.txt", "text/plain", 6, "object",
                            "private", "human:artifact-owner@issue.test", None, None)
    located = LocatedArtifact(workspace, artifact)
    share_port.locate.return_value = located
    effect = getattr(share_port, operation)
    effect.side_effect = PublicShareRefused(403, "No access to this artifact")
    admin = sign_in(inbox_workspace, "artifact-admin", "admin")
    fields = {"network": workspace_id, "kind": "file", "id": "file"}
    payload = {"json": fields} if method == "POST" else {"params": fields}

    response = client.request(method, "/v1/public-shares", headers=admin, **payload)

    assert response.status_code == 403 and response.json()["message"] == "No access to this artifact"
    args = (located, None) if method == "POST" else (located,)
    effect.assert_called_once_with(*args)
