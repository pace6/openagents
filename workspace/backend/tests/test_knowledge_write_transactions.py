"""Database transaction checks for Knowledge's unit of work."""

import json
from contextlib import contextmanager

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import cache
from app.business.access import Principal, WorkspaceCredentials
from app.business.knowledge_writes import EntryCreation, EntryEdit, KnowledgeWrites
from app.business.owned_changes import EntryChanges
from app.business.public_shares import StagePublicLinks
from app.database import SessionLocal
from app.infrastructure.postgres.conversations import PostgresUnitOfWork, schedule_effects
from app.infrastructure.postgres.knowledge_writes import (
    PostgresKnowledgeChangeRecorder, PostgresKnowledgeEntryWrites, PostgresKnowledgeFolders, PostgresKnowledgeWriteAccess,
    open_knowledge_write_scope,
)
from app.infrastructure.postgres.owned_changes import PostgresEntries
from app.infrastructure.postgres.public_shares import PostgresPublicLinks
from app.models import KnowledgeBody, KnowledgeEntry, KnowledgeFolder, PublicShare, Workspace
from app.services.agent_stream import ui_wake_channel
from tests.knowledge_characterization_helpers import entry_events, seed_entry, seed_workspace


def operations():
    work = PostgresUnitOfWork(schedule_effects)
    return KnowledgeWrites(work, PostgresKnowledgeEntryWrites(), PostgresKnowledgeFolders(), PostgresKnowledgeWriteAccess(),
                           StagePublicLinks(PostgresPublicLinks()),
                           PostgresKnowledgeChangeRecorder(EntryChanges(work, PostgresEntries())))


@contextmanager
def refuse_sql_write(engine, table, operation, condition):
    with engine.begin() as connection:
        connection.exec_driver_sql(f"""
            CREATE TRIGGER knowledge_test_refuse BEFORE {operation} ON {table}
            FOR EACH ROW WHEN ({condition})
            BEGIN SELECT RAISE(ABORT, 'Knowledge characterization refused write'); END
        """)
    try:
        yield
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TRIGGER knowledge_test_refuse")


def change_state(writes, workspace, operation):
    credentials = WorkspaceCredentials(workspace["token"], None)
    actor = Principal("machine")
    if operation == "created":
        writes.create_entry(workspace["id"], actor, credentials,
                            EntryCreation("Retained body", "committed before the event"), "human:user")
    elif operation == "folder_renamed":
        writes.rename_folder(credentials, None, "Root", "Renamed", "human:user")
    elif operation == "folder_deleted":
        writes.delete_folder(credentials, "Root", "human:user")
    elif operation == "restored":
        writes.restore_entry(workspace["id"], actor, credentials, writes.locate_local("entry"), "human:user")
    elif operation == "deleted":
        writes.delete_entry(workspace["id"], actor, credentials, writes.locate_active("entry"))
    else:
        writes.edit_entry(workspace["id"], actor, credentials, writes.locate_active("entry"),
                          EntryEdit(content="Committed edit"), "human:user")


@pytest.mark.parametrize("operation", ["created", "updated", "deleted", "restored", "folder_renamed", "folder_deleted"])
def test_second_event_failure_leaves_primary_change_committed(db, monkeypatch, operation):
    """KnowledgeChangeRecorder.record fails after the Knowledge unit of work has committed."""
    engine = db.get_bind()
    workspace = seed_workspace(db, "knowledge-event-failure")
    folder = "Root/Leaf" if operation == "restored" else "Root"
    if operation not in ("restored", "created"):
        db.add(KnowledgeFolder(workspace_id=workspace["id"], path=folder))
    status = "deleted" if operation in ("restored", "folder_deleted") else "active"
    if operation != "created":
        seed_entry(db, workspace, "entry", folder_path=folder, status=status, visibility="public")
    db.commit()
    topics = []

    def collect_hint(channel, body):
        if channel == ui_wake_channel(workspace["id"]):
            topics.append(json.loads(body)["topics"])

    monkeypatch.setattr(cache, "publish_event", collect_hint)
    with refuse_sql_write(engine, "events", "INSERT", f"NEW.type = 'workspace.knowledge.{operation}'"):
        with SessionLocal() as writer, open_knowledge_write_scope(writer, writer.get(Workspace, workspace["id"])):
            with pytest.raises(IntegrityError, match="Knowledge characterization refused write"):
                change_state(operations(), workspace, operation)

    assert topics == [["knowledge"]]
    with Session(engine) as reader:
        row = reader.scalars(select(KnowledgeEntry).where(KnowledgeEntry.workspace_id == workspace["id"])).one()
        assert row.status == ("deleted" if operation in ("deleted", "folder_deleted") else "active")
        paths = {"restored": {"Root", "Root/Leaf"}, "folder_renamed": {"Renamed"}, "folder_deleted": set(), "created": set()}
        row_paths = {"folder_renamed": "Renamed", "created": ""}
        assert row.folder_path == row_paths.get(operation, folder)
        assert set(reader.scalars(select(KnowledgeFolder.path))) == paths.get(operation, {"Root"})
        markdown = {"created": "committed before the event", "updated": "Committed edit"}
        assert reader.get(KnowledgeBody, row.id).content == markdown.get(operation, "Stored Markdown")
        assert entry_events(reader, workspace) == []


@pytest.mark.parametrize(("operation", "path", "initial"), [
    ("folder_renamed", "Root/Leaf", "active"),
    ("restored", "Root/Leaf", "deleted"),
])
def test_failed_state_write_rolls_back_folder_subtree_and_entry(db, operation, path, initial):
    """UnitOfWork.commit rolls back staged folder writes when the entry UPDATE fails."""
    engine = db.get_bind()
    workspace = seed_workspace(db, "knowledge-state-rollback")
    original_folders = {"Root", path} if operation == "folder_renamed" else set()
    db.add_all(KnowledgeFolder(workspace_id=workspace["id"], path=value) for value in original_folders)
    seed_entry(db, workspace, "entry", folder_path=path, status=initial, visibility="public")
    db.commit()
    with refuse_sql_write(engine, "knowledge_entries", "UPDATE", "NEW.id = 'entry'"):
        with SessionLocal() as writer, open_knowledge_write_scope(writer, writer.get(Workspace, workspace["id"])):
            with pytest.raises(IntegrityError, match="Knowledge characterization refused write"):
                change_state(operations(), workspace, operation)

    with Session(engine) as reader:
        row = reader.get(KnowledgeEntry, "entry")
        assert (row.folder_path, row.status) == (path, initial)
        assert set(reader.scalars(select(KnowledgeFolder.path))) == original_folders
        assert entry_events(reader, workspace) == []


def test_bearer_only_write_commits_knowledge_without_recording_an_event(db, monkeypatch):
    """KnowledgeWriteAccess.recording_target requires the request's Workspace credential."""
    engine = db.get_bind()
    workspace = seed_workspace(db, "knowledge-bearer-only")
    actor = Principal("human", email="record-owner@example.test", role="owner", workspace_id=workspace["id"])
    topics = []
    monkeypatch.setattr(cache, "publish_event", lambda channel, body: topics.append((channel, body)))
    with SessionLocal() as writer, open_knowledge_write_scope(writer, writer.get(Workspace, workspace["id"])):
        receipt = operations().create_entry(workspace["id"], actor, WorkspaceCredentials(None, "Bearer ignored"),
                                            EntryCreation("Bearer note", "the body"), "human:user")
    with Session(engine) as reader:
        assert reader.get(KnowledgeBody, receipt.entry.id).content == "the body"
        assert entry_events(reader, workspace) == []
    assert [json.loads(body)["topics"] for channel, body in topics if channel == ui_wake_channel(workspace["id"])] == [
        ["knowledge"],
    ]


def test_bot_records_the_successful_create_and_edit_after_each_state_commit(db, monkeypatch):
    """KnowledgeChangeRecorder.record commits each event and emits its discover hint."""
    from app.business.files import AgentReader

    workspace = seed_workspace(db, "knowledge-bot-record")
    topics = []
    monkeypatch.setattr(cache, "publish_event", lambda channel, body: topics.append((channel, body)))
    bot = AgentReader("nok", "owner@example.test")
    with SessionLocal() as writer, open_knowledge_write_scope(writer, bot_workspace=lambda: workspace["id"]):
        writes = operations()
        made = writes.bot_create(workspace["id"], bot, "?????????????", "???? 10 ??? 13 ???????", "", None, False)
        writes.bot_edit(workspace["id"], bot, made.entry.id, EntryEdit(content="???? 11 ??? 13 ???????"), False)
    with Session(db.get_bind()) as reader:
        row = reader.get(KnowledgeEntry, made.entry.id)
        assert (row.owner, row.visibility) == ("openagents:nok", "public")
        assert reader.get(KnowledgeBody, row.id).content == "???? 11 ??? 13 ???????"
        events = entry_events(reader, workspace)
        assert {event.type for event in events} == {"workspace.knowledge.created", "workspace.knowledge.updated"}
        assert all(event.source == "openagents:nok" and event.target == "core" and event.payload["entry_id"] == row.id
                   for event in events)
    assert [json.loads(body)["topics"] for channel, body in topics if channel == ui_wake_channel(workspace["id"])] == [
        ["knowledge"], ["discover"], ["knowledge"], ["discover"],
    ]
    assert not [body for channel, body in topics if channel == f"ws:{workspace['id']}:events"]



def test_link_revocation_shares_the_knowledge_delete_commit(db):
    """UnitOfWork.commit persists the entry and the staged link revocation together."""
    workspace = seed_workspace(db, "knowledge-link-delete")
    seed_entry(db, workspace, "release-notes", title="Release notes", visibility="private",
               owner="human:knowledge-owner@issue.test", body="| Result |\\n| --- |\\n| Ready |")
    db.add(PublicShare(workspace_id=workspace["id"], resource_kind="knowledge", resource_id="release-notes",
                       token="listed-link", title="Release notes", created_by="human:knowledge-owner@issue.test",
                       storage_key="release-snapshot"))
    db.commit()
    engine = db.get_bind()
    owner = Principal("human", email="knowledge-owner@issue.test", role="member", workspace_id=workspace["id"])
    credentials = WorkspaceCredentials(workspace["token"], None)

    def committed():
        with Session(engine) as reader:
            row = reader.get(KnowledgeEntry, "release-notes")
            revoked = reader.scalar(select(PublicShare.revoked_at).where(PublicShare.token == "listed-link"))
            return row.status, revoked is not None

    def delete(writer):
        with open_knowledge_write_scope(writer, writer.get(Workspace, workspace["id"])):
            writes = operations()
            writes.delete_entry(workspace["id"], owner, credentials, writes.locate_active("release-notes"))

    with refuse_sql_write(engine, "public_shares", "UPDATE", "OLD.revoked_at IS NULL"):
        with SessionLocal() as writer, pytest.raises(IntegrityError, match="Knowledge characterization refused write"):
            delete(writer)
    assert committed() == ("active", False)

    observed = []
    with SessionLocal() as writer:
        def observe(_writer):
            observed.append(committed())

        event.listen(writer, "before_commit", observe)
        try:
            delete(writer)
        finally:
            event.remove(writer, "before_commit", observe)
    assert observed[0] == ("active", False)
    assert all(phase in {("active", False), ("deleted", True)} for phase in observed)
    assert committed() == ("deleted", True)
