"""Approval driven-port contracts against PostgreSQL."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.business.approvals import ActionApproval
from app.infrastructure.postgres.approvals import PostgresApprovals
from app.infrastructure.postgres.conversations import open_read_scope
from app.models import ApprovalRequest, Workspace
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
