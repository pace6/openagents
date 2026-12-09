"""PostgreSQL behavior of the file record ports used by publications."""


from sqlalchemy.orm import Session

from app.business.file_publications import PROJECT_TYPE
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileRecords
from app.models import FileRecord, Workspace
from tests.postgres_helpers import pg  # noqa: F401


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
