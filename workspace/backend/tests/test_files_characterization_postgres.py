"""Files and Issue attachment adapter cases against the real PostgreSQL schema."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileRecords
from app.models import FileRecord
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_files_characterization_adapters import insert_file, record_workspace  # noqa: F401


def test_file_remove_rolls_back_when_a_deferred_trigger_refuses_commit(db, pg, record_workspace):
    """Files.remove stages deletion so a failed PostgreSQL commit preserves the entire row."""
    ws = record_workspace
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    insert_file(db, ws, "plan", "report.md", "human:mia@issue.test", status="deleted",
                deleted_at=now, trash_path="report.md", trash_id="entry")
    db.commit()
    with pg.begin() as conn:
        conn.execute(text("CREATE FUNCTION refuse_commit() RETURNS trigger LANGUAGE plpgsql AS "
                          "'BEGIN RAISE EXCEPTION ''test database refused the commit''; END'"))
        conn.execute(text("CREATE CONSTRAINT TRIGGER refused_files_purge AFTER DELETE ON files "
                          "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION refuse_commit()"))
    try:
        with Session(pg) as remover, open_read_scope(remover, ws):
            PostgresFileRecords().remove(remover.get(FileRecord, "plan"))
            remover.flush()
            with pytest.raises(DBAPIError, match="test database refused the commit"):
                remover.commit()
            remover.rollback()
    finally:
        with pg.begin() as conn:
            conn.execute(text("DROP TRIGGER refused_files_purge ON files"))
            conn.execute(text("DROP FUNCTION refuse_commit()"))
    with Session(pg) as observer:
        found = observer.get(FileRecord, "plan")
        assert (found.status, found.trash_id, found.trash_path, found.deleted_at, found.storage_key) == (
            "deleted", "entry", "report.md", now, "plan",
        )
