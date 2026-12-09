"""Rehearse e108 startup and rollback with PostgreSQL and isolated legacy files."""

from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import storage
from app.config import config
from app.models import EventRecord, KnowledgeEntry, Workspace
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.knowledge_writes import PostgresKnowledgeEntryWrites


def _drop_legacy_objects(db, schema):
    db.exec_driver_sql(f'DROP INDEX IF EXISTS "{schema}".idx_events_chat_text_trgm')
    db.exec_driver_sql(f'DROP TABLE IF EXISTS "{schema}".knowledge_bodies')


@pytest.fixture
def legacy(postgres_scratch, tmp_path, monkeypatch):
    engine, schema = postgres_scratch
    migration = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic")).get_revision("e108").module
    monkeypatch.setattr(migration.context, "is_offline_mode", lambda: False)
    path = tmp_path / "legacy"
    monkeypatch.setattr(config, "FILE_STORAGE_BACKEND", "local")
    monkeypatch.setattr(config, "FILE_STORAGE_PATH", str(path))
    monkeypatch.setattr(storage, "_store", None)
    wid = str(uuid4())
    with engine.begin() as db:
        _drop_legacy_objects(db, schema)
        db.execute(text("DELETE FROM knowledge_entries"))
        db.execute(text("DELETE FROM events"))
        db.execute(Workspace.__table__.insert(), {"id": wid, "name": "e108 fixture"})
    return engine, migration, path, wid


def _entries(legacy, *names):
    engine, _, _, wid = legacy
    keys = {name: f"{wid}/{name}/{name}.md" for name in names}
    with engine.begin() as db:
        db.execute(KnowledgeEntry.__table__.insert(), [
            {"id": name, "workspace_id": wid, "slug": name, "title": name, "created_by": "human:user",
             "storage_key": key} for name, key in keys.items()
        ])
    return keys


def _rehearse(db, migration, method):
    # e108 needs public for gin_trgm_ops. Its unqualified names must only
    # resolve to rehearsal objects, including when a private object is absent.
    public_names = db.scalars(text("""
        SELECT relname FROM pg_class
        WHERE relnamespace = 'public'::regnamespace AND relname IN (
            'events', 'knowledge_entries', 'knowledge_bodies',
            'idx_events_chat_text_trgm', 'idx_knowledge_body_trgm'
        ) ORDER BY relname
    """)).all()
    assert not public_names, "e108 rehearsal would reach public objects: " + ", ".join(public_names)
    db.rollback()  # End the catalog read's implicit transaction before Alembic starts its own.

    context = MigrationContext.configure(db)
    with context.begin_transaction(), Operations.context(context):
        getattr(migration, method)()


def _run(legacy, method="upgrade"):
    engine, migration, _, _ = legacy
    with engine.connect() as db:
        _rehearse(db, migration, method)


@pytest.mark.parametrize("table,index", [
    ("events", "idx_events_chat_text_trgm"), ("knowledge_bodies", "idx_knowledge_body_trgm"),
])
def test_e108_rebuilds_the_invalid_index_left_by_a_failed_concurrent_build(legacy, postgres_scratch, table, index):
    engine, _, _, wid = legacy
    _, schema = postgres_scratch
    _entries(legacy, "first", "second")
    store = storage.get_file_store()
    for name in ("first", "second"):
        store.save(wid, name, f"{name}.md", name.encode())
    with engine.begin() as db:
        db.execute(EventRecord.__table__.insert(), [
            {"id": name, "network_id": wid, "type": "workspace.message.posted", "source": "human:user",
             "target": "channel/room", "timestamp": 1, "payload": {"content": name}} for name in ("first", "second")
        ])

    def fail_build(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index} "):
            # A real PostgreSQL CREATE failure leaves the same INVALID catalog entry as interruption.
            return f'CREATE UNIQUE INDEX CONCURRENTLY {index} ON "{schema}".{table} ((1))', parameters
        return statement, parameters

    event.listen(engine, "before_cursor_execute", fail_build, retval=True)
    try:
        with pytest.raises(IntegrityError) as failure:
            _run(legacy)
        assert failure.value.orig.pgcode == "23505"
    finally:
        event.remove(engine, "before_cursor_execute", fail_build)
    with engine.connect() as db:
        assert db.scalar(text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"),
                         {"name": index}) is False

    _run(legacy)
    with engine.connect() as db:
        assert db.execute(text("""
            SELECT c.relname, i.indisvalid, am.amname FROM pg_index i
            JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_am am ON am.oid=c.relam
            WHERE c.relnamespace=current_schema()::regnamespace
            AND c.relname IN ('idx_events_chat_text_trgm', 'idx_knowledge_body_trgm') ORDER BY c.relname
        """)).all() == [("idx_events_chat_text_trgm", True, "gin"), ("idx_knowledge_body_trgm", True, "gin")]


@pytest.mark.parametrize("present", [False, True], ids=["absent-path", "none-of-the-keys-found"])
def test_e108_refuses_an_absent_or_wrong_file_store(legacy, present):
    engine, _, path, _ = legacy
    _entries(legacy, "missing")
    if present:
        path.mkdir()
    expected = "none of the keyed" if present else "configured local"
    with pytest.raises(RuntimeError, match=expected):
        _run(legacy)
    with engine.connect() as db:
        assert db.scalar(text("SELECT to_regclass('knowledge_bodies')")) is None
    assert path.exists() == present


def test_e108_logs_missing_files_and_downgrade_skips_only_their_unedited_empty_bodies(legacy, postgres_scratch, caplog):
    """Migration smoke test for the rehearsal's namespace, upgrade and downgrade."""
    engine, migration, path, wid = legacy
    _, schema = postgres_scratch
    keys = _entries(legacy, "valid", "still-missing", "reappeared", "edited")
    store = storage.get_file_store()
    store.save(wid, "valid", "valid.md", b"old content")

    # Uncommitted decoys are visible to the rehearsal but invisible to other workers.
    with engine.connect() as db:
        db.exec_driver_sql("CREATE TABLE public.knowledge_bodies (entry_id text)")
        db.exec_driver_sql("CREATE INDEX idx_events_chat_text_trgm ON public.knowledge_bodies (entry_id)")
        db.exec_driver_sql("CREATE INDEX idx_knowledge_body_trgm ON public.knowledge_bodies (entry_id)")
        # The private names are absent, so an unqualified drop would reach a decoy.
        _drop_legacy_objects(db, schema)
        message = (
            "e108 rehearsal would reach public objects: "
            "idx_events_chat_text_trgm, idx_knowledge_body_trgm, knowledge_bodies"
        )
        for method in ("upgrade", "downgrade"):
            with pytest.raises(AssertionError, match=message):
                _rehearse(db, migration, method)
        assert db.exec_driver_sql("""
            SELECT to_regclass('public.knowledge_bodies') IS NOT NULL,
                   to_regclass('public.idx_events_chat_text_trgm') IS NOT NULL,
                   to_regclass('public.idx_knowledge_body_trgm') IS NOT NULL
        """).one() == (True, True, True)
        db.rollback()

    _run(legacy)
    for name in ("still-missing", "reappeared", "edited"):
        assert any(name in record.getMessage() and "migrating as empty" in record.getMessage()
                   for record in caplog.records)
    with engine.connect() as db:
        edited = db.execute(text("SELECT content, legacy_file_missing FROM knowledge_bodies WHERE entry_id='edited'"))
        assert edited.one() == ("", True)
    store.save(wid, "reappeared", "reappeared.md", b"real content")
    with Session(engine) as db:
        with open_read_scope(db, ""):
            PostgresKnowledgeEntryWrites().write_body("edited", "")
        db.commit()

    _run(legacy, "downgrade")
    assert not (path / keys["still-missing"]).exists()
    assert store.read(keys["reappeared"]) == b"real content"
    assert store.read(keys["edited"]) == b""
    with engine.connect() as db:
        assert db.scalar(text("SELECT storage_key FROM knowledge_entries WHERE id='still-missing'")) == keys["still-missing"]
