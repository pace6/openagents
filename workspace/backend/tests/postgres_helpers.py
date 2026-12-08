"""HTTP database fixture backed by the module's private PostgreSQL schema."""

from contextlib import contextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.database import Base, SessionLocal
from tests import conftest


@contextmanager
def _postgres_test(postgres_scratch, monkeypatch, drain, *, bind_workers=False):
    engine, schema = postgres_scratch
    with monkeypatch.context() as patch:
        patch.setattr(conftest, "TestingSessionLocal", sessionmaker(bind=engine, autoflush=False))
        if bind_workers:
            patch.setitem(SessionLocal.kw, "bind", engine)
        try:
            yield engine
        finally:
            drain()
            # Qualified names and no CASCADE keep TRUNCATE in this schema.
            tables = ", ".join(f'"{schema}"."{t.name}"' for t in Base.metadata.tables.values())
            with engine.begin() as conn:
                conn.execute(text(f"TRUNCATE {tables}"))


@pytest.fixture(autouse=True)
def pg(postgres_scratch, setup_database, monkeypatch, drain_workspace_executors):
    with _postgres_test(postgres_scratch, monkeypatch, drain_workspace_executors) as engine:
        yield engine


@pytest.fixture(autouse=True)
def worker_pg(postgres_scratch, setup_database, monkeypatch, drain_workspace_executors):
    with _postgres_test(postgres_scratch, monkeypatch, drain_workspace_executors, bind_workers=True) as engine:
        yield engine
