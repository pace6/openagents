"""HTTP database fixture backed by the module's private PostgreSQL schema."""

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.database import Base
from tests import conftest


@pytest.fixture(autouse=True)
def pg(postgres_scratch, monkeypatch):
    engine, schema = postgres_scratch
    monkeypatch.setattr(conftest, "TestingSessionLocal", sessionmaker(bind=engine, autoflush=False))
    yield engine
    # Every table is qualified with this suite's random schema. TRUNCATE
    # without CASCADE cannot follow a reference into another schema.
    tables = ", ".join(f'"{schema}"."{t.name}"' for t in Base.metadata.tables.values())
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables}"))
