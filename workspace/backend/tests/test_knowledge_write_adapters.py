"""SQLite queries for Knowledge write ports."""

from sqlalchemy.orm import Session

from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.knowledge_writes import PostgresKnowledgeEntryWrites, PostgresKnowledgeFolders
from app.models import KnowledgeFolder
from tests.knowledge_characterization_helpers import seed_entry, seed_workspace


def test_slug_is_reserved_in_trash(db):
    """KnowledgeEntryWrites.slug_taken counts an existing deleted entry."""
    workspace = seed_workspace(db, "knowledge-slug-write")
    seed_entry(db, workspace, "trash", slug="plan", status="deleted")
    db.commit()
    with open_read_scope(db, workspace["id"]):
        store = PostgresKnowledgeEntryWrites()
        assert store.slug_taken("plan", None)


def test_branch_removes_only_exact_path_and_descendants(db):
    """KnowledgeFolders.branch stages removal of the matching folder rows."""
    home = seed_workspace(db, "knowledge-folder-branch")
    db.add_all([
        KnowledgeFolder(workspace_id=home["id"], path="Root"),
        KnowledgeFolder(workspace_id=home["id"], path="Root/Child"),
        KnowledgeFolder(workspace_id=home["id"], path="Ops"),
    ])
    db.commit()
    with open_read_scope(db, home["id"]):
        branch = PostgresKnowledgeFolders().branch("Root")
        assert set(branch.paths) == {"Root", "Root/Child"}
        branch.remove()
        db.commit()
    with Session(db.get_bind()) as reader:
        assert reader.get(KnowledgeFolder, (home["id"], "Root")) is None
        assert reader.get(KnowledgeFolder, (home["id"], "Root/Child")) is None
        assert reader.get(KnowledgeFolder, (home["id"], "Ops")) is not None


def test_folder_entries_include_trash_at_exact_path_and_below(db):
    """KnowledgeEntryWrites.in_folder includes trashed descendants."""
    home = seed_workspace(db, "knowledge-folder-entry")
    seed_entry(db, home, "live", folder_path="Root")
    seed_entry(db, home, "trash", folder_path="Root/Child", status="deleted")
    db.commit()
    with open_read_scope(db, home["id"]):
        assert {row.read().id for row in PostgresKnowledgeEntryWrites().in_folder("Root")} == {"live", "trash"}


def test_body_write_uses_the_database_with_a_legacy_file_key(db, monkeypatch):
    """KnowledgeEntryWrites.write_body persists Markdown without reading the old file key."""
    import pytest
    from app.models import KnowledgeBody

    workspace = seed_workspace(db, "knowledge-body")
    text = "# Markdown\n\n???????\nedited\n"
    seed_entry(db, workspace, "reference", body="# Markdown\n\n???????\n", storage_key="old/file.md")
    db.commit()

    def no_file():
        pytest.fail("Knowledge body write touched file storage")

    monkeypatch.setattr("app.storage.get_file_store", no_file)
    with open_read_scope(db, workspace["id"]):
        PostgresKnowledgeEntryWrites().write_body("reference", text)
        db.commit()
    with Session(db.get_bind()) as reader:
        body = reader.get(KnowledgeBody, "reference")
        assert body.content == text
