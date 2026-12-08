"""Real Access decisions for the public-link artifact adapter."""

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.business.public_shares import FileArtifact, LocatedArtifact, PublicLinkIdentity, ShareSnapshot, SnapshotKeys
from app.infrastructure.postgres.access import workspace_access_snapshot
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.public_shares import PostgresArtifactActor, PostgresPublicLinks
from app.models import ApprovalRequest, PublicShare, Workspace
from app.services.access_model import Principal
from tests.postgres_helpers import pg  # noqa: F401


def test_artifact_read_authority_does_not_grant_private_file_access_to_an_admin(db):
    """ArtifactActor.may_read separates a private file's owner from a Workspace admin."""
    workspace = Workspace(name="Artifact review")
    db.add(workspace)
    db.commit()
    wid = str(workspace.id)
    file = FileArtifact("file", wid, "active", "report.txt", "text/plain", 6, "object",
                        "private", "human:artifact-owner@issue.test", None, None)
    located = LocatedArtifact(workspace_access_snapshot(workspace), file)
    owner = Principal("human", email="artifact-owner@issue.test", role="member", workspace_id=wid)
    admin = Principal("human", email="artifact-admin@issue.test", role="admin", workspace_id=wid)

    with open_read_scope(db, wid):
        assert PostgresArtifactActor(owner).may_read(located)
        assert not PostgresArtifactActor(admin).may_read(located)

def test_staged_snapshot_persists_the_approval_link(db, pg):
    """PublicLinks.stage_snapshot preserves the approval id on the published link row."""
    workspace = Workspace(name="Public links")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    db.add(ApprovalRequest(id="approval", workspace_id=wid, channel_name="general", requested_by="agent-alpha",
                           kind="public_share_request", action="Create a public link", status="approved"))
    db.commit()
    stamp = datetime.now(timezone.utc)
    identity = PublicLinkIdentity("share", wid, "file", "file", "token")
    snapshot = ShareSnapshot("report.md", "text/markdown", b"# done", [], None)

    with open_read_scope(db, wid):
        published = PostgresPublicLinks().stage_snapshot(
            identity, snapshot, SnapshotKeys("public-shares/token/report.md", None),
            creator="human:mia@issue.test", expiry=None, stamp=stamp, approval="approval",
        )
        db.commit()

    with Session(pg) as reader:
        row = reader.get(PublicShare, published.id)
        assert row.approval_id == "approval" and row.revoked_at is None


def test_retire_commits_revocation_of_the_expired_token(db, pg):
    """PublicLinks.retire marks the original expired link's committed row revoked."""
    workspace = Workspace(name="Public links")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    stamp = datetime.now(timezone.utc)
    db.add(PublicShare(id="old", workspace_id=wid, resource_kind="file", resource_id="file", token="expired",
                       created_by="human:mia@issue.test", title="report.md", content_type="text/markdown",
                       size=6, storage_key="public-shares/expired/report.md", expires_at=stamp - timedelta(minutes=1)))
    db.commit()

    with open_read_scope(db, wid):
        links = PostgresPublicLinks()
        expired = links.current("file", "file")
        links.retire(expired, stamp)
        db.commit()

    with Session(pg) as reader:
        assert reader.get(PublicShare, "old").revoked_at is not None
