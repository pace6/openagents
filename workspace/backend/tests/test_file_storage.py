"""File storage totals through the records adapter."""

from app.business.files import StorageUsage
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileRecords
from app.models import FileRecord, Workspace


def test_files_usage_aggregates_only_active_and_trashed_bytes_in_the_workspace(db):
    """Files.usage sums private and public files, separates trash and excludes other Workspaces."""
    first = Workspace(name="Files usage")
    other = Workspace(name="Foreign usage")
    db.add_all([first, other])
    db.flush()
    with open_read_scope(db, first.id):
        assert PostgresFileRecords().usage() == StorageUsage(0, 0)
    db.add_all([
        FileRecord(workspace_id=first.id, filename="a.txt", content_type="text/plain",
                   size=120, status="active", channel_name="channel-a", storage_key="a", uploaded_by="human:user"),
        FileRecord(workspace_id=first.id, filename="private.txt", content_type="text/plain",
                   size=300, status="active", owner="human:someone@example.com", visibility="private", storage_key="b",
                   uploaded_by="human:user"),
        FileRecord(workspace_id=first.id, filename="deleted.txt", content_type="text/plain",
                   size=80, status="deleted", storage_key="c", uploaded_by="human:user"),
        FileRecord(workspace_id=other.id, filename="a.txt", content_type="text/plain",
                   size=999, status="active", channel_name="channel-a", storage_key="d", uploaded_by="human:user"),
    ])
    db.flush()
    with open_read_scope(db, first.id):
        assert PostgresFileRecords().usage() == StorageUsage(420, 80)
