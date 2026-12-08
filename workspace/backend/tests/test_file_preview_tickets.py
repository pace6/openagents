"""The stored ticket facts behind web project previews."""

import hashlib
from datetime import datetime, timedelta, timezone

import pytest

from app.business.file_publications import PROJECT_TYPE, TicketGrant
from app.business.files import PersonReader
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresPreviewTickets
from app.models import FileRecord, ProjectPreviewTicket, Workspace


@pytest.fixture
def project_record(db):
    workspace = Workspace(name="Preview ticket test")
    db.add(workspace)
    db.flush()
    file = FileRecord(id="project", workspace_id=workspace.id, filename="site.webproject.zip",
                      storage_key="bundle", uploaded_by="human:mia@issue.test", content_type=PROJECT_TYPE, size=39)
    db.add(file)
    db.flush()
    return workspace, file


def test_preview_tickets_issue_hashes_the_token_and_drops_expired_rows(db, project_record):
    """PreviewTickets.issue saves the bundle key, principal and duration and clears expired tickets."""
    workspace, file = project_record
    before = datetime.now(timezone.utc)
    principal = {"kind": "human", "email": "mia@issue.test", "agent_name": None}
    db.add_all([
        ProjectPreviewTicket(id="expired", file_id=file.id, storage_key=file.storage_key, principal=principal,
                             expires_at=before - timedelta(minutes=1)),
        ProjectPreviewTicket(id="current", file_id=file.id, storage_key=file.storage_key, principal=principal,
                             expires_at=before + timedelta(minutes=1)),
    ])
    db.flush()
    with open_read_scope(db, workspace.id):
        secret = PostgresPreviewTickets().issue(PersonReader("mia@issue.test", "member"), file, 3600)
    db.flush()
    digest = hashlib.sha256(secret.encode()).hexdigest()
    row = db.get(ProjectPreviewTicket, digest)
    assert secret != digest and db.get(ProjectPreviewTicket, secret) is None
    assert (row.file_id, row.storage_key, row.principal) == (file.id, "bundle", principal)
    expiry = row.expires_at.replace(tzinfo=timezone.utc)
    assert before + timedelta(hours=1) <= expiry <= datetime.now(timezone.utc) + timedelta(hours=1)
    assert db.get(ProjectPreviewTicket, "current") is not None
    assert db.get(ProjectPreviewTicket, "expired") is None


def test_preview_tickets_grant_distinguishes_unknown_expired_and_current_tokens(db, project_record):
    """PreviewTickets.grant looks up the hashed token and reports its expiry and typed reader facts."""
    _, project = project_record
    before = datetime.now(timezone.utc)
    for token, expiry in (("old", before - timedelta(minutes=1)), ("fresh", before + timedelta(minutes=1))):
        db.add(ProjectPreviewTicket(
            id=hashlib.sha256(token.encode()).hexdigest(), file_id=project.id, storage_key="bundle",
            principal={"kind": "agent", "email": None, "agent_name": "writer"}, expires_at=expiry,
        ))
    db.flush()
    with open_read_scope(db, None):
        tickets = PostgresPreviewTickets()
        assert tickets.grant("absent") is None
        assert tickets.grant("old") == TicketGrant("project", "bundle", True, "agent", None, "writer")
        assert tickets.grant("fresh") == TicketGrant("project", "bundle", False, "agent", None, "writer")
