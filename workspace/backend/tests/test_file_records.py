"""Files port adapter tests with stored rows."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.business.files import AgentReader, FileQuery, MachineReader, PersonReader
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileRecords
from app.models import FileRecord, User, Workspace, WorkspaceMember, WorkspaceMembership
from app.services.access_model import create_grant
from tests.files_helpers import FILE_LAYOUT


@pytest.fixture
def file_records(db):
    local = Workspace(name="Files records")
    foreign = Workspace(name="Foreign records")
    mia = User(email="mia@issue.test")
    db.add_all([local, foreign, mia])
    db.flush()
    db.add(WorkspaceMembership(workspace_id=local.id, user_id=mia.id, role="member"))
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    rows = {}
    for i, (name, owner, visibility) in enumerate(FILE_LAYOUT):
        row = FileRecord(id=f"local-{i}", workspace_id=local.id, filename=name, content_type="text/markdown",
                         size=3, storage_key=f"obj-{i}", uploaded_by=owner, owner=owner, visibility=visibility,
                         created_at=start + timedelta(minutes=i))
        db.add(row)
        rows[name] = row
    db.add(FileRecord(id="foreign-control", workspace_id=foreign.id, filename="Reports/q1.md",
                      content_type="text/markdown", size=3, storage_key="foreign", uploaded_by="human:mia@issue.test",
                      owner="human:mia@issue.test", visibility="public", created_at=start + timedelta(hours=1)))
    db.flush()
    create_grant(db, local.id, resource_kind="file", resource_id=rows["Reports/deep/q4.md"].id, grantee_kind="human",
                 grantee_id=mia.email, rights=["read"], granted_by="ben@issue.test")
    db.commit()
    return local, rows, PersonReader(mia.email, "member")


def test_files_page_applies_workspace_status_and_visibility_before_paging(db, file_records):
    """Files.page counts readable rows in the requested state before applying offset and limit."""
    workspace, rows, mia = file_records
    records = PostgresFileRecords()
    with open_read_scope(db, workspace.id):
        pages = [records.page(mia, FileQuery(limit=2, offset=offset)) for offset in (0, 2, 4)]
        assert [total for _, total in pages] == [5, 5, 5]
        assert [[file.filename for file in found] for found, _ in pages] == [
            ["notes.md", "Reports/deep/.keep"], ["Reports/deep/q4.md", "Reports/q3.md"], ["Reports/q1.md"],
        ]
        everything, total = records.page(MachineReader(), FileQuery(limit=200))
        assert total == len(FILE_LAYOUT) and {file.id for file in everything} == {file.id for file in rows.values()}
        filtered = rows["Reports/q1.md"]
        filtered.channel_name = rows["notes.md"].channel_name = "wanted"
        db.flush()
        assert records.page(mia, FileQuery(channel_name="wanted", uploaded_by="human:mia@issue.test")) == (
            [filtered], 1)
        rows["Reports/q3.md"].status = rows["ben.md"].status = "deleted"
        db.flush()
        assert records.page(mia, FileQuery(status="deleted")) == ([rows["Reports/q3.md"]], 1)


def test_files_under_uses_literal_folder_prefix_and_reader_facts(db, file_records):
    """Files.under applies workspace, active status, literal folder and read predicates."""
    workspace, rows, mia = file_records
    rows["Reports/q1.md"].filename = "Sales_2026/q1.md"
    rows["Reports/q3.md"].filename = "Sales_2026/q3.md"
    rows["Reports/deep/q4.md"].filename = "Sales_2026/deep/q4.md"
    rows["Reports/q2.md"].filename = "Sales_2026/q2.md"
    rows["Reports/deep/.keep"].filename = "SalesX2026/deep/.keep"
    rows["Reports/q3.md"].status = "deleted"
    db.get(FileRecord, "foreign-control").filename = "Sales_2026/q1.md"
    db.flush()
    with open_read_scope(db, workspace.id):
        found = PostgresFileRecords().under(mia, "Sales_2026")
        assert {row.id for row in found} == {rows["Reports/q1.md"].id, rows["Reports/deep/q4.md"].id}


def test_file_records_replace_content_requires_the_original_status_name_and_key(db, file_records):
    """FileRecords.replace_content changes the key and size only on the exact active version."""
    workspace, rows, _ = file_records
    row = rows["Reports/q1.md"]
    records = PostgresFileRecords()
    old = SimpleNamespace(id=row.id, filename=row.filename)
    key = row.storage_key
    with open_read_scope(db, workspace.id):
        assert records.replace_content(old, key, "winner", 4) is True
        assert records.replace_content(old, key, "loser", 100) is False
        row.filename = "Reports/renamed.md"
        db.flush()
        assert records.replace_content(old, "winner", "same-key-old-name", 100) is False
        row.status = "deleted"
        db.flush()
        assert records.replace_content(row, "winner", "same-key-deleted", 100) is False
    db.expire(row)
    assert (row.storage_key, row.size) == ("winner", 4)


def test_files_trashed_includes_hidden_records_but_excludes_other_workspaces(db, file_records):
    """Files.trashed selects only the Workspace's deleted records for the operation to filter."""
    workspace, rows, _ = file_records
    rows["Reports/q3.md"].status = rows["ben.md"].status = "deleted"
    db.get(FileRecord, "foreign-control").status = "deleted"
    db.flush()
    with open_read_scope(db, workspace.id):
        assert {row.id for row in PostgresFileRecords().trashed()} == {
            rows["Reports/q3.md"].id, rows["ben.md"].id,
        }


def test_files_bot_reach_includes_its_owners_reads_and_keeps_workspace_status_and_folder_scope(db, file_records):
    """Files.bot_reach queries both the bot's and its local owner's readable files."""
    workspace, rows, owner = file_records
    bot = AgentReader("writer", owner.email)
    db.add(WorkspaceMember(workspace_id=workspace.id, agent_name=bot.agent_name, owner_email=owner.email))
    db.add(FileRecord(id="bot-draft", workspace_id=workspace.id, filename="Reports/q0.md",
                      content_type="text/markdown", size=2, storage_key="owned",
                      owner="openagents:writer", uploaded_by="openagents:writer", visibility="private"))
    db.add(FileRecord(id="nearby", workspace_id=workspace.id, filename="ReportsX/x.md",
                      content_type="text/markdown", size=2, storage_key="nearby",
                      owner="openagents:writer", uploaded_by="openagents:writer", visibility="public"))
    rows["Reports/q3.md"].status = "deleted"
    db.flush()
    with open_read_scope(db, workspace.id):
        records = PostgresFileRecords()
        active = records.bot_reach(bot, "active", "Reports", True)
        assert [row.filename for row in active] == ["Reports/deep/.keep", "Reports/deep/q4.md", "Reports/q0.md", "Reports/q1.md"]
        deleted = records.bot_reach(bot, "deleted", "Reports", False)
        assert [row.id for row in deleted] == [rows["Reports/q3.md"].id]
