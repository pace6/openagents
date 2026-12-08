"""Real Access decisions for the public-link artifact adapter."""

from app.business.public_shares import FileArtifact, LocatedArtifact
from app.infrastructure.postgres.access import workspace_access_snapshot
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.public_shares import PostgresArtifactActor
from app.models import Workspace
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
