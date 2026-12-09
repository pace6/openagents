"""PostgreSQL behavior of the file record ports used by publications."""

import time
from concurrent.futures import ThreadPoolExecutor
from queue import Queue

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.business.file_publications import PROJECT_TYPE
from app.business.file_writes import NewFile
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileRecords
from app.models import FileRecord, Workspace
from tests.postgres_helpers import pg  # noqa: F401


def test_file_lock_waits_then_returns_the_previous_publishers_committed_revision(db, pg):
    """Files.lock holds the row while its publisher works and reads the winning revision."""
    workspace = Workspace(name="Publication race")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    db.add(FileRecord(id="project", workspace_id=wid, filename="Dashboard.webproject.zip", content_type=PROJECT_TYPE,
                      storage_key="original", size=1, uploaded_by="human:mia@issue.test"))
    db.commit()

    reader_pid = Queue()

    def read_competing_update():
        with Session(pg) as reader, open_read_scope(reader, wid):
            reader_pid.put(reader.scalar(text("SELECT pg_backend_pid()")))
            row = PostgresFileRecords().lock("project")
            return row.filename, row.storage_key

    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            with open_read_scope(db, wid):
                holder_pid = db.scalar(text("SELECT pg_backend_pid()"))
                row = PostgresFileRecords().lock("project")
                pending = executor.submit(read_competing_update)
                pid = reader_pid.get(timeout=5)
                deadline = time.monotonic() + 5
                with pg.connect() as observer:
                    blocked = False
                    while not pending.done() and time.monotonic() < deadline:
                        blockers = observer.execute(text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}).scalar_one()
                        if holder_pid in blockers:
                            blocked = True
                            break
                        time.sleep(0.01)
                assert blocked and not pending.done(), "the competing file read did not wait for the first publisher"
                row.filename, row.storage_key = "From A.webproject.zip", "revision-a"
                db.commit()
        finally:
            db.rollback()
        assert pending.result(timeout=5) == ("From A.webproject.zip", "revision-a")


def test_file_add_can_stage_two_projects_of_one_title(db, pg):
    """Files.add stages both same-title records and leaves durability to the caller."""
    workspace = Workspace(name="Concurrent creates")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    db.commit()
    name = "Dashboard.webproject.zip"

    def publication(id_):
        return NewFile(id_, name, PROJECT_TYPE, 1, f"bundle-{id_}", "human:mia@issue.test",
                       "human:mia@issue.test", "private", None)

    with open_read_scope(db, wid):
        first = PostgresFileRecords().add(publication("a"), flush=False)
    db.flush()
    with Session(pg) as observer:
        assert observer.get(FileRecord, first.id) is None
    with Session(pg) as competing, open_read_scope(competing, wid):
        second = PostgresFileRecords().add(publication("b"), flush=False)
        assert first.id != second.id
        competing.commit()
    db.commit()
    with Session(pg) as observer:
        rows = observer.scalars(select(FileRecord).where(FileRecord.workspace_id == wid).order_by(FileRecord.id))
        assert [(row.id, row.filename, row.storage_key) for row in rows] == [
            ("a", name, "bundle-a"), ("b", name, "bundle-b"),
        ]


def test_save_keeps_the_publication_row_refreshable_after_the_parent_commit(db, pg):
    """Files.save leaves a loaded file capable of reading a competing committed update."""
    workspace = Workspace(name="Publication readback")
    db.add(workspace)
    db.flush()
    wid = workspace.id
    file = FileRecord(id="publication", workspace_id=wid, filename="Dashboard.webproject.zip",
                      storage_key="original", content_type=PROJECT_TYPE, size=1, uploaded_by="human:mia@issue.test")
    db.add(file)
    db.commit()
    with open_read_scope(db, wid):
        file.filename, file.storage_key = "Next.webproject.zip", "first-update"
        PostgresFileRecords().save(file)
        db.commit()
    with Session(pg) as competing:
        other = competing.get(FileRecord, "publication")
        assert (other.filename, other.storage_key) == ("Next.webproject.zip", "first-update")
        other.filename, other.storage_key, other.size = "Other.webproject.zip", "competing-version", 4096
        competing.commit()
    assert (file.filename, file.storage_key, file.size) == ("Other.webproject.zip", "competing-version", 4096)
