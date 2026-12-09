"""Knowledge characterization at real PostgreSQL commit and lock boundaries."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from app import cache
from app.database import SessionLocal, get_db
from app.models import Channel, KnowledgeBody, KnowledgeEntry, KnowledgeFolder, ResourceGrant
from app.services.agent_stream import ui_wake_channel
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.knowledge_characterization_helpers import bot_call, bot_token, entry_events, seed_bot, seed_entry, seed_workspace
from tests.postgres_helpers import worker_pg as pg  # noqa: F401
from tests.test_approval_characterization_postgres import wait_for_lock


@contextmanager
def pause_after_statement(engine, matches):
    """Pause the first matching statement after SQL, keeping its transaction open."""
    arrived, resume = Event(), Event()
    backend = []

    def hold(connection, _cursor, statement, _params, _context, _executemany):
        """Record the backend holding the write and wait until the test releases it."""
        if not arrived.is_set() and matches(statement):
            backend.append(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            arrived.set()
            assert resume.wait(8), "Knowledge transaction gate was not released"

    event.listen(engine, "after_cursor_execute", hold)
    try:
        yield arrived, resume, backend
    finally:
        resume.set()
        event.remove(engine, "after_cursor_execute", hold)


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


@contextmanager
def pause_after_request_commit(monkeypatch, integration_app, matches):
    """Gate a request after its production SessionLocal commit and before expired row readback."""
    monkeypatch.delitem(integration_app.dependency_overrides, get_db)
    committed, release = Event(), Event()

    def tag_write(session, _context, _instances):
        """Identify the transaction whose committed readback the test holds."""
        if any(matches(row) for row in session.dirty):
            session.info["knowledge_readback_gate"] = True

    def hold_after_commit(session):
        """Wait after the change became visible to another connection."""
        if session.info.pop("knowledge_readback_gate", False):
            committed.set()
            assert release.wait(8), "readback gate was not released"

    event.listen(SessionLocal, "before_flush", tag_write)
    event.listen(SessionLocal, "after_commit", hold_after_commit)
    try:
        yield committed, release
    finally:
        release.set()
        event.remove(SessionLocal, "before_flush", tag_write)
        event.remove(SessionLocal, "after_commit", hold_after_commit)


def test_update_expired_row_supplies_event_and_receipt_metadata(client, integration_app, pg, db, sign_in, monkeypatch):
    """characterization; split in P2–P3. An edit rereads its row after the state commit."""
    workspace = seed_workspace(db, "knowledge-reread")
    owner = sign_in(workspace, "writer", role="owner")
    seed_entry(db, workspace, "reference", owner="human:writer@issue.test", visibility="private")
    db.commit()
    path = "/v1/knowledge/reference"
    with ThreadPoolExecutor(max_workers=1) as pool, pause_after_request_commit(
        monkeypatch, integration_app, lambda row: isinstance(row, KnowledgeEntry) and row.title == "First title",
    ) as (committed, release):
        first = pool.submit(client.put, path, headers={**owner, **machine(workspace)}, json={
            "network": workspace["id"], "title": "First title", "content": "First body",
        })
        assert committed.wait(5), "first edit did not commit through SessionLocal"
        with Session(pg) as reader:
            assert reader.get(KnowledgeEntry, "reference").title == "First title"
            assert reader.get(KnowledgeBody, "reference").content == "First body"
            assert entry_events(reader, workspace) == []
        second = saved(client.put(path, headers=owner, json={
            "network": workspace["id"], "title": "Second title", "content": "Second body",
        }))
        assert second["title"] == "Second title"
        release.set()
        receipt = saved(first.result(timeout=5))

    assert (receipt["title"], receipt["slug"], receipt["content"]) == ("Second title", "second-title", "First body")
    with Session(pg) as reader:
        assert reader.get(KnowledgeBody, "reference").content == "Second body"
        (recorded,) = entry_events(reader, workspace)
        assert (recorded.type, recorded.source, recorded.target) == ("workspace.knowledge.updated", "human:user", "core")
        assert recorded.payload == {"entry_id": "reference", "slug": "second-title", "title": "Second title"}


def test_same_path_folder_creates_wait_on_workspace_lock_and_return_the_same_path(client, pg, db):
    """characterization; split in P2–P3. The first insert keeps the Workspace locked until it commits."""
    workspace = seed_workspace(db, "knowledge-folder-lock")
    fields = {"network": workspace["id"], "path": "Notes"}

    with ThreadPoolExecutor(max_workers=2) as pool, pause_after_statement(
        pg, lambda sql: sql.startswith("INSERT INTO knowledge_folders"),
    ) as (arrived, resume, backend):
        first = pool.submit(client.post, "/v1/knowledge-folders", headers=machine(workspace), json=fields)
        assert arrived.wait(5), "first folder insert was not reached"
        with Session(pg) as reader:
            assert reader.get(KnowledgeFolder, (workspace["id"], "Notes")) is None
        second = pool.submit(client.post, "/v1/knowledge-folders", headers=machine(workspace), json=fields)
        wait_for_lock(pg, backend[0], "%FROM workspaces%FOR UPDATE%", second)
        resume.set()
        assert saved(first.result(timeout=5)) == {"path": "Notes"}
        assert saved(second.result(timeout=5)) == {"path": "Notes"}

    with Session(pg) as reader:
        assert reader.scalars(select(KnowledgeFolder.path)).all() == ["Notes"]
        assert entry_events(reader, workspace) == []


def test_restore_waits_for_folder_delete_then_recreates_the_path(client, pg, db):
    """characterization; split in P2–P3. Folder removal wins during restore's Workspace lock wait."""
    workspace = seed_workspace(db, "knowledge-restore-lock")
    seed_entry(db, workspace, "trash", folder_path="Notes", status="deleted", visibility="public")
    db.add(KnowledgeFolder(workspace_id=workspace["id"], path="Notes"))
    db.commit()

    with ThreadPoolExecutor(max_workers=2) as pool, pause_after_statement(
        pg, lambda sql: sql.startswith("DELETE FROM knowledge_folders"),
    ) as (arrived, resume, backend):
        delete = pool.submit(client.delete, "/v1/knowledge-folders", headers=machine(workspace),
                             params={"network": workspace["id"], "path": "notes"})
        assert arrived.wait(5), "folder delete was not reached"
        restore = pool.submit(client.post, "/v1/knowledge/trash/restore", headers=machine(workspace),
                              json={"network": workspace["id"]})
        wait_for_lock(pg, backend[0], "%FROM workspaces%FOR UPDATE%", restore)
        with Session(pg) as reader:
            assert reader.get(KnowledgeFolder, (workspace["id"], "Notes")) is not None
            assert reader.get(KnowledgeEntry, "trash").status == "deleted"
        resume.set()
        assert saved(delete.result(timeout=5)) == {"path": "Notes", "status": "deleted"}
        assert saved(restore.result(timeout=5))["folder_path"] == "Notes"

    with Session(pg) as reader:
        assert reader.get(KnowledgeFolder, (workspace["id"], "Notes")) is not None
        assert reader.get(KnowledgeEntry, "trash").status == "active"


def test_rename_checks_destination_after_taking_workspace_lock(client, pg, db):
    """characterization; split in P2–P3. Rename sees the destination created while it waited."""
    workspace = seed_workspace(db, "knowledge-rename-lock")
    db.add(KnowledgeFolder(workspace_id=workspace["id"], path="Source"))
    db.commit()

    with ThreadPoolExecutor(max_workers=1) as pool, pg.connect() as blocker:
        transaction = blocker.begin()
        try:
            backend = blocker.scalar(text("SELECT pg_backend_pid()"))
            blocker.execute(text("SELECT id FROM workspaces WHERE id = :id FOR UPDATE"), {"id": workspace["id"]})
            rename = pool.submit(client.patch, "/v1/knowledge-folders", headers=machine(workspace), json={
                "network": workspace["id"], "path": "source", "new_path": "Destination",
            })
            wait_for_lock(pg, backend, "%FROM workspaces%FOR UPDATE%", rename)
            blocker.execute(text("INSERT INTO knowledge_folders (workspace_id, path) VALUES (:id, 'Destination')"),
                            {"id": workspace["id"]})
            transaction.commit()
            result = rename.result(timeout=5)
        finally:
            if transaction.is_active:
                transaction.rollback()
    assert result.status_code == 409 and result.json()["message"] == 'A folder named "Destination" already exists'
    with Session(pg) as reader:
        assert set(reader.scalars(select(KnowledgeFolder.path))) == {"Source", "Destination"}
        assert entry_events(reader, workspace) == []


def test_point_read_checks_the_grant_after_locating_the_entry(client, pg, db, sign_in):
    """characterization; split in P2–P3. The point read sees a grant revoked after its entry SELECT."""
    workspace = seed_workspace(db, "knowledge-fresh-permission")
    owner = sign_in(workspace, "writer", role="owner")
    reader = sign_in(workspace, "reader")
    seed_entry(db, workspace, "private", visibility="private", owner="human:writer@issue.test")
    db.add(ResourceGrant(id="knowledge-read", workspace_id=workspace["id"], resource_kind="knowledge",
                         resource_id="private", grantee_kind="human", grantee_id="reader@issue.test", rights=["read"]))
    db.commit()
    path = "/v1/knowledge/private"
    assert saved(client.get(path, headers=reader))["content"] == "Stored Markdown"

    with ThreadPoolExecutor(max_workers=1) as pool, pause_after_statement(
        pg, lambda sql: "FROM knowledge_entries" in sql and "knowledge_entries.id =" in sql,
    ) as (arrived, resume, _backend):
        pending = pool.submit(client.get, path, headers=reader)
        assert arrived.wait(5), "point lookup did not reach PostgreSQL"
        revoked = saved(client.delete("/v1/grants/knowledge-read", headers=owner, params={"network": workspace["id"]}))
        assert revoked["revoked"] is True
        resume.set()
        refusal = pending.result(timeout=5)
    assert refusal.status_code == 403 and refusal.json()["message"] == "No access to this knowledge entry"


def test_bot_search_keeps_its_shared_policy_when_an_act_grant_commits_mid_read(client, pg, db, sign_in):
    """characterization; split in P2–P3. A search keeps its initial sharing choice across its candidate reads."""
    workspace = seed_workspace(db, "knowledge-shared-window")
    owner = sign_in(workspace, "writer", role="owner")
    sign_in(workspace, "reader")
    cfg = seed_bot(db, workspace)
    seed_entry(db, workspace, "owner-private", visibility="private", owner="human:writer@issue.test")
    db.commit()
    token = bot_token(cfg)

    with ThreadPoolExecutor(max_workers=1) as pool, pause_after_statement(
        pg, lambda sql: "FROM knowledge_entries" in sql and "ORDER BY knowledge_entries.updated_at" in sql,
    ) as (arrived, resume, _backend):
        pending = pool.submit(bot_call, client, token, "search", {"query": ""})
        assert arrived.wait(5), "Knowledge search did not reach the candidate read"
        grant = saved(client.post("/v1/grants", headers=owner, json={
            "network": workspace["id"], "resource_kind": "agent", "resource_id": cfg.agent_name,
            "grantee_kind": "human", "grantee_id": "reader@issue.test", "rights": ["act"],
        }))
        assert grant["created"] is True
        resume.set()
        started_unshared = saved(pending.result(timeout=5))
    started_shared = saved(bot_call(client, token, "search", {"query": ""}))
    assert started_unshared["ok"] and "- id owner-private" in started_unshared["text"]
    assert started_shared["ok"] and "has nothing you may read" in started_shared["text"]


def test_room_pin_rechecks_entry_status_after_committing_the_pin(client, integration_app, pg, db, sign_in, monkeypatch):
    """characterization; split in P2–P3. The committed pin remains while the receipt reports unavailability."""
    workspace = seed_workspace(db, "knowledge-room-pin")
    owner = sign_in(workspace, "writer", role="owner")
    channel = Channel(workspace_id=workspace["id"], name="room", status="active", visibility="public",
                      owner_email="writer@issue.test", created_by="human:writer@issue.test")
    db.add(channel)
    seed_entry(db, workspace, "entry", owner="human:writer@issue.test", visibility="public")
    db.commit()
    channel_id = channel.id
    reference = {"kind": "knowledge", "id": "entry"}
    with ThreadPoolExecutor(max_workers=1) as pool, pause_after_request_commit(
        monkeypatch, integration_app, lambda row: isinstance(row, Channel) and row.pinned_artifact == reference,
    ) as (committed, release):
        pending = pool.submit(client.patch, "/v1/channels/room/artifact", headers=owner, json={
            "network": workspace["id"], "artifact": reference,
        })
        assert committed.wait(5), "room pin did not commit"
        with Session(pg) as reader:
            assert reader.get(Channel, channel_id).pinned_artifact == reference
            assert reader.get(KnowledgeEntry, "entry").status == "active"
        saved(client.delete("/v1/knowledge/entry", headers=owner, params={"network": workspace["id"]}))
        release.set()
        result = saved(pending.result(timeout=5))
    assert result == {"artifact": None, "unavailable": True, "can_pin": True}
    with Session(pg) as reader:
        assert reader.get(Channel, channel_id).pinned_artifact == reference
        assert reader.get(KnowledgeEntry, "entry").status == "deleted"


def test_same_slug_competitor_wins_after_selection_before_insert(integration_app, pg, db):
    """characterization; split in P2–P3. Two requests can select one slug and the losing write rolls back."""
    workspace = seed_workspace(db, "knowledge-racy-slug")
    path = "/v1/knowledge"
    body = {"network": workspace["id"], "title": "Same title"}
    http = TestClient(integration_app, raise_server_exceptions=False)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool, pause_after_statement(
            pg, lambda sql: sql.startswith("SELECT knowledge_entries.id") and "knowledge_entries.slug =" in sql,
        ) as (arrived, resume, _backend):
            first = pool.submit(http.post, path, headers=machine(workspace), json={**body, "content": "loser"})
            assert arrived.wait(5), "first slug selection was not reached"
            winner = saved(http.post(path, headers=machine(workspace), json={**body, "content": "winner"}))
            assert winner["slug"] == "same-title"
            resume.set()
            assert first.result(timeout=5).status_code == 500
    finally:
        http.close()

    with Session(pg) as reader:
        assert reader.scalars(select(KnowledgeEntry.slug)).all() == ["same-title"]
        assert reader.get(KnowledgeBody, winner["id"]).content == "winner"
        (recorded,) = entry_events(reader, workspace)
        assert recorded.payload["entry_id"] == winner["id"]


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
