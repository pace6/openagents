"""The publications record lock under real PostgreSQL."""

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileRecords
from app.models import FileRecord, Workspace
from tests.postgres_helpers import pg  # noqa: F401


def test_publication_records_lock_keeps_the_loaded_file_until_the_writer_finishes(db, pg):
    """PublicationRecords.lock locks even a deleted record outside the supplied Workspace."""
    request_workspace = Workspace(name="Caller")
    record_workspace = Workspace(name="Record owner")
    db.add_all([request_workspace, record_workspace])
    db.flush()
    row = FileRecord(id="preview", workspace_id=record_workspace.id, filename="site.livepreview.json",
                     content_type="application/x.openagents.live-preview+json", size=5, storage_key="old",
                     status="deleted", uploaded_by="human:mia@issue.test")
    db.add(row)
    db.commit()
    statement = select(FileRecord).where(FileRecord.id == row.id).with_for_update(nowait=True)
    with open_read_scope(db, request_workspace.id):
        assert PostgresFileRecords().lock("preview") is row
        assert row.status == "deleted"
        with Session(pg) as other, pytest.raises(OperationalError) as locked:
            other.scalar(statement)
        assert locked.value.orig.pgcode == "55P03"
    db.rollback()
    with Session(pg) as other:
        assert other.scalar(statement).storage_key == "old"
