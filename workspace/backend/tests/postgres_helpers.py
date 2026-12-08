"""HTTP database fixture backed by the module's private PostgreSQL schema."""

from contextlib import contextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.database import Base, SessionLocal
from tests import conftest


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
                        # Qualified names and no CASCADE keep TRUNCATE in this schema.
                        tables = ", ".join(f'"{schema}"."{t.name}"' for t in Base.metadata.tables.values())
                        with engine.begin() as conn:
                            conn.execute(text(f"TRUNCATE {tables}"))
    finally:
        if not conftest.background_stopping:
            patch.undo()


@pytest.fixture(autouse=True)
def pg(postgres_scratch, setup_database, drain_workspace_executors):
    """Give request dependencies and the db fixture a private PostgreSQL schema.

    SessionLocal keeps its outer binding. Teardown drains tracked work before
    truncating the schema and restoring the request-session factory. A drain
    timeout ends the session with the schema and bindings in place.
    """
    with _postgres_test(postgres_scratch, drain_workspace_executors) as engine:
        yield engine


@pytest.fixture(autouse=True)
def worker_pg(postgres_scratch, setup_database, drain_workspace_executors):
    """Give request dependencies, the db fixture and SessionLocal the same schema.

    Workers can read committed rows through the teardown drain. The fixture
    then truncates the schema and restores both session bindings. A drain
    timeout ends the session with all three bindings in place.
    """
    with _postgres_test(postgres_scratch, drain_workspace_executors, bind_workers=True) as engine:
        yield engine
