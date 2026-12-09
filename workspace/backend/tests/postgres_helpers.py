"""HTTP database fixture backed by the module's private PostgreSQL schema."""

from contextlib import contextmanager
from graphlib import CycleError, TopologicalSorter

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import sessionmaker

from app.database import Base, SessionLocal
from tests import conftest


_TABLE_CLEANUP_FACTS = text("""
    SELECT relation.oid::bigint AS id, relation.relname AS name,
           (
               relation.relkind <> 'r' OR relation.relrowsecurity OR relation.relhasrules
               OR EXISTS (
                   SELECT 1 FROM pg_catalog.pg_inherits
                   WHERE inhparent = relation.oid
               )
               OR EXISTS (
                   SELECT 1 FROM pg_catalog.pg_trigger
                   WHERE tgrelid = relation.oid AND NOT tgisinternal
               )
           ) AS needs_truncate,
           ARRAY(
               SELECT conrelid::bigint FROM pg_catalog.pg_constraint
               WHERE contype = 'f' AND confrelid = relation.oid
           ) AS dependents
    FROM pg_catalog.pg_class AS relation
    JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = relation.relnamespace
    WHERE namespace.nspname = :schema AND relation.relname::text = ANY(:tables)
""")


def _clear_postgres_tables(conn: Connection, schema: str) -> None:
    """Clear committed fixture rows while keeping sequence positions."""
    names = [table.name for table in Base.metadata.tables.values()]
    assert names, "PostgreSQL fixture tables must register before cleanup"

    quote = conn.dialect.identifier_preparer.quote_identifier
    tables = {name: f"{quote(schema)}.{quote(name)}" for name in names}
    relations = conn.execute(_TABLE_CLEANUP_FACTS, {"schema": schema, "tables": names}).all()
    by_id = {row.id: row for row in relations}

    def truncate():
        # RESTRICT keeps foreign keys outside this fixture's tables from cascading.
        conn.exec_driver_sql("TRUNCATE " + ", ".join(tables.values()))

    # DELETE must neither fire custom triggers nor cascade outside the fixture.
    if len(relations) != len(tables) or any(
        row.needs_truncate or any(child not in by_id for child in row.dependents) for row in relations
    ):
        truncate()
        return

    # Row estimates may be stale immediately after a test's commit.
    occupancy_query = " UNION ALL ".join(
        f"SELECT {row.id} WHERE EXISTS (SELECT 1 FROM {tables[row.name]})" for row in relations
    )
    occupied = set(conn.exec_driver_sql(occupancy_query).scalars())
    graph = {key: set(by_id[key].dependents) & occupied for key in occupied}
    try:
        delete_order = list(TopologicalSorter(graph).static_order())
    except CycleError:
        truncate()
        return

    if delete_order:
        conn.exec_driver_sql("; ".join(f"DELETE FROM ONLY {tables[by_id[key].name]}" for key in delete_order))


@contextmanager
def _postgres_test(postgres_scratch, drain, *, bind_workers=False):
    """Bind sessions for one case and drain before touching its PostgreSQL rows.

    Keep both bindings live through the drain and schema cleanup. Work that
    outlives the drain stops the session with the bindings and rows intact. A completed
    worker's error propagates after cleanup and restoration of the bindings.
    """
    engine, schema = postgres_scratch
    patch = pytest.MonkeyPatch()
    try:
        patch.setattr(conftest, "TestingSessionLocal", sessionmaker(bind=engine, autoflush=False))
        if bind_workers:
            patch.setitem(SessionLocal.kw, "bind", engine)
        try:
            yield engine
        finally:
            if not conftest.background_stopping:
                try:
                    drain()
                finally:
                    if not conftest.background_stopping:
                        with engine.begin() as conn:
                            _clear_postgres_tables(conn, schema)
    finally:
        if not conftest.background_stopping:
            patch.undo()


@pytest.fixture(autouse=True)
def pg(postgres_scratch, setup_database, drain_workspace_executors):
    """Give request dependencies and the db fixture a private PostgreSQL schema.

    SessionLocal keeps its outer binding. Teardown drains tracked work before
    clearing the schema and restoring the request-session factory. A drain
    timeout ends the session with the schema and bindings in place.
    """
    with _postgres_test(postgres_scratch, drain_workspace_executors) as engine:
        yield engine


@pytest.fixture(autouse=True)
def worker_pg(postgres_scratch, setup_database, drain_workspace_executors):
    """Give request dependencies, the db fixture and SessionLocal the same schema.

    Workers can read committed rows through the teardown drain. The fixture
    then clears the schema and restores both session bindings. A drain
    timeout ends the session with all three bindings in place.
    """
    with _postgres_test(postgres_scratch, drain_workspace_executors, bind_workers=True) as engine:
        yield engine
