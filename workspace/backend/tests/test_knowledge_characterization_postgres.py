"""Knowledge characterization at real PostgreSQL commit and rollback boundaries."""

import json
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import cache
from app.models import KnowledgeBody, KnowledgeEntry, KnowledgeFolder
from app.services.agent_stream import ui_wake_channel
from tests.characterization_helpers import machine
from tests.knowledge_characterization_helpers import entry_events, seed_entry, seed_workspace
from tests.postgres_helpers import worker_pg as pg  # noqa: F401


@contextmanager
def refuse_sql_write(engine, table, operation, condition="TRUE"):
    """Refuse a particular real write in this test's isolated schema."""
    with engine.begin() as connection:
        connection.exec_driver_sql("""
            CREATE FUNCTION knowledge_test_refuse() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Knowledge characterization refused write';
            END;
            $$
        """)
        connection.exec_driver_sql(f"""
            CREATE TRIGGER knowledge_test_refuse BEFORE {operation} ON {table}
            FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION knowledge_test_refuse()
        """)
    try:
        yield
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP TRIGGER knowledge_test_refuse ON {table}")
            connection.exec_driver_sql("DROP FUNCTION knowledge_test_refuse()")


@pytest.mark.parametrize("operation", ["updated", "deleted", "restored", "folder_renamed", "folder_deleted"])
def test_second_event_failure_leaves_primary_change_committed(integration_app, pg, db, monkeypatch, operation):
    """characterization; split in P2–P3. A failed record answers 500 after the distinct state change."""
    workspace = seed_workspace(db, "knowledge-event-failure")
    folder = "Root/Leaf" if operation == "restored" else "Root"
    if operation != "restored":
        db.add(KnowledgeFolder(workspace_id=workspace["id"], path=folder))
    initial_status = "deleted" if operation in ("restored", "folder_deleted") else "active"
    seed_entry(db, workspace, "entry", folder_path=folder, status=initial_status, visibility="public")
    db.commit()
    scope = {"network": workspace["id"]}
    requests = {
        "updated": ("PUT", "/v1/knowledge/entry", {"json": {**scope, "content": "Committed edit"}}),
        "deleted": ("DELETE", "/v1/knowledge/entry", {"params": scope}),
        "restored": ("POST", "/v1/knowledge/entry/restore", {"json": scope}),
        "folder_renamed": ("PATCH", "/v1/knowledge-folders", {"json": {**scope, "path": "Root", "new_path": "Renamed"}}),
        "folder_deleted": ("DELETE", "/v1/knowledge-folders", {"params": {**scope, "path": "Root"}}),
    }
    method, path, arguments = requests[operation]
    topics = []

    def collect_hint(channel, body):
        """Observe only the external Workspace UI stream transport."""
        if channel == ui_wake_channel(workspace["id"]):
            topics.append(json.loads(body)["topics"])

    monkeypatch.setattr(cache, "publish_event", collect_hint)
    http = TestClient(integration_app, raise_server_exceptions=False)
    try:
        with refuse_sql_write(pg, "events", "INSERT", f"NEW.type = 'workspace.knowledge.{operation}'"):
            result = http.request(method, path, headers=machine(workspace), **arguments)
        assert result.status_code == 500, result.text
    finally:
        http.close()
    assert topics == [["knowledge"]]

    with Session(pg) as reader:
        row = reader.get(KnowledgeEntry, "entry")
        assert row.status == ("deleted" if operation in ("deleted", "folder_deleted") else "active")
        assert row.folder_path == ("Renamed" if operation == "folder_renamed" else folder)
        paths = {"restored": {"Root", "Root/Leaf"}, "folder_renamed": {"Renamed"}, "folder_deleted": set()}
        assert set(reader.scalars(select(KnowledgeFolder.path))) == paths.get(operation, {"Root"})
        assert reader.get(KnowledgeBody, row.id).content == (
            "Committed edit" if operation == "updated" else "Stored Markdown"
        )
        assert entry_events(reader, workspace) == []


@pytest.mark.parametrize("operation", ["rename", "restore"])
def test_failed_state_write_rolls_back_folder_subtree_and_entry(integration_app, pg, db, operation):
    """characterization; split in P2–P3. The folder writes roll back if the primary entry change fails."""
    workspace = seed_workspace(db, "knowledge-state-rollback")
    folder = "Root/Leaf"
    status = "active" if operation == "rename" else "deleted"
    if operation == "rename":
        db.add_all(KnowledgeFolder(workspace_id=workspace["id"], path=path) for path in ("Root", folder))
    seed_entry(db, workspace, "entry", folder_path=folder, status=status, visibility="public")
    db.commit()
    http = TestClient(integration_app, raise_server_exceptions=False)
    try:
        with refuse_sql_write(pg, "knowledge_entries", "UPDATE", "NEW.id = 'entry'"):
            if operation == "rename":
                result = http.patch("/v1/knowledge-folders", headers=machine(workspace), json={
                    "network": workspace["id"], "path": "Root", "new_path": "Renamed",
                })
            else:
                result = http.post("/v1/knowledge/entry/restore", headers=machine(workspace),
                                   json={"network": workspace["id"]})
        assert result.status_code == 500, result.text
    finally:
        http.close()

    with Session(pg) as reader:
        row = reader.get(KnowledgeEntry, "entry")
        assert (row.folder_path, row.status) == (folder, status)
        original_folders = {"Root", folder} if operation == "rename" else set()
        assert set(reader.scalars(select(KnowledgeFolder.path))) == original_folders
        assert entry_events(reader, workspace) == []
