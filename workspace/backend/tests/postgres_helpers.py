"""HTTP database fixture backed by the module's private PostgreSQL schema."""

from contextlib import contextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.database import Base, SessionLocal
from tests import conftest


@contextmanager
def _postgres_test(postgres_scratch, monkeypatch, drain, *, bind_workers=False):
    """Bind sessions for one case and drain before touching its PostgreSQL rows.

    Keep both bindings live through the drain and schema cleanup. Work that
    outlives the drain stops the session before truncation. A completed
    worker's error propagates after cleanup and restoration of the bindings.
    """
    engine, schema = postgres_scratch
    with monkeypatch.context() as patch:
        patch.setattr(conftest, "TestingSessionLocal", sessionmaker(bind=engine, autoflush=False))
        if bind_workers:
            patch.setitem(SessionLocal.kw, "bind", engine)
        try:
            yield engine
        finally:
            try:
                drain()
            finally:
                if conftest.overdue_background_work_is_running():
                    pytest.exit("PostgreSQL test still has background work running after the drain", returncode=1)
                # Qualified names and no CASCADE keep TRUNCATE in this schema.
                tables = ", ".join(f'"{schema}"."{t.name}"' for t in Base.metadata.tables.values())
                with engine.begin() as conn:
                    conn.execute(text(f"TRUNCATE {tables}"))


@pytest.fixture(autouse=True)
def pg(postgres_scratch, setup_database, monkeypatch, drain_workspace_executors):
    """Give request dependencies and the db fixture a private PostgreSQL schema.

    SessionLocal keeps its outer binding. Teardown drains tracked work before
    truncating the schema and restoring the request-session factory.
    """
    with _postgres_test(postgres_scratch, monkeypatch, drain_workspace_executors) as engine:
        yield engine


@pytest.fixture(autouse=True)
def worker_pg(postgres_scratch, setup_database, monkeypatch, drain_workspace_executors):
    """Give request dependencies, the db fixture and SessionLocal the same schema.

    Workers can read committed rows through the teardown drain. The fixture
    then truncates the schema and restores both session bindings.
    """
    with _postgres_test(postgres_scratch, monkeypatch, drain_workspace_executors, bind_workers=True) as engine:
        yield engine
