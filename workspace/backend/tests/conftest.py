# -*- coding: utf-8 -*-
"""
Test fixtures for the workspace backend.

Uses a private SQLite database per test so request and worker sessions can
share committed state without sharing a connection or transaction.
"""

from concurrent.futures import Future, wait
import os
from threading import Lock, Thread
from time import monotonic
from types import SimpleNamespace
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL, create_engine, event, text
from sqlalchemy.orm import sessionmaker

# Same SQLite shims the dev server installs (JSONB/UUID compilation, UTC-aware
# datetimes). The suite used to register its own partial copy, so tests ran
# against a SQLite that behaved differently from the one developers run.
from app.database import Base, SessionLocal, get_db, install_sqlite_compat  # noqa: E402

install_sqlite_compat()

# Now import the app (which loads models)
from app.main import app  # noqa: E402


def _set_sqlite_pragma(dbapi_conn, connection_record):
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


# Translate Postgres-specific server defaults (NOW(), gen_random_uuid()) to
# SQLite-friendly equivalents at SQL-emit time. Production uses Postgres and
# is unaffected — this only fires for the test engine. Without this, CREATE
# TABLE fails because SQLite doesn't recognize NOW().
def _rewrite_pg_to_sqlite(conn, cursor, statement, parameters, context, executemany):
    if "DEFAULT NOW()" in statement:
        statement = statement.replace("DEFAULT NOW()", "DEFAULT CURRENT_TIMESTAMP")
    if "DEFAULT gen_random_uuid()" in statement:
        # SQLite has no UUID generator; Python-side default=_uuid handles INSERTs.
        statement = statement.replace("DEFAULT gen_random_uuid()", "")
    return statement, parameters


TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False)


@pytest.fixture(scope="module")
def postgres_scratch():
    uri = os.getenv("OPENAGENTS_TEST_POSTGRES_SCRATCH_URL")
    if not uri:
        pytest.skip("set OPENAGENTS_TEST_POSTGRES_SCRATCH_URL to run PostgreSQL checks")
    schema = "workspace_test_" + uuid.uuid4().hex
    admin = create_engine(uri)
    assert admin.dialect.name == "postgresql"
    scratch = create_engine(uri, connect_args={"options": f"-csearch_path={schema},public -cstatement_timeout=10000"})
    with admin.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public"))
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    try:
        Base.metadata.create_all(scratch, checkfirst=False)
        yield scratch, schema
    finally:
        scratch.dispose()
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture(autouse=True)
def setup_database(tmp_path, monkeypatch):
    path = tmp_path / "workspace.sqlite"
    engine = create_engine(URL.create("sqlite", database=str(path)))
    event.listen(engine, "connect", _set_sqlite_pragma)
    event.listen(engine, "before_cursor_execute", _rewrite_pg_to_sqlite, retval=True)
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"
    Base.metadata.create_all(bind=engine)

    monkeypatch.setitem(app.dependency_overrides, get_db, override_get_db)
    original_bind = SessionLocal.kw.get("bind")
    TestingSessionLocal.configure(bind=engine)
    SessionLocal.configure(bind=engine)
    try:
        yield
    finally:
        TestingSessionLocal.configure(bind=None)
        SessionLocal.configure(bind=original_bind)
        engine.dispose()
        path.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def drain_workspace_executors(setup_database, monkeypatch):
    """Wait for submitted work, including work submitted by a follow-up."""
    from app.read_composition import _effects
    from app.services import notify, workflow
    from app.services.cloud_agent import _cloud_executor, _followup_executor

    submitted = {}
    lock = Lock()

    def track(submit, label):
        def wrapped(fn, *args, **kwargs):
            future = submit(fn, *args, **kwargs)
            with lock:
                submitted[future] = label
            return future
        return wrapped

    for executor, label in ((_cloud_executor, "cloud invocation"),
                            (_followup_executor, "cloud follow-up"),
                            (_effects, "conversation effect")):
        monkeypatch.setattr(executor, "submit", track(executor.submit, label))

    def track_callback(fn, label):
        finished = Future()
        with lock:
            submitted[finished] = label

        def wrapped(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            finally:
                finished.set_result(None)

        return wrapped

    # Notification pushes use the test database from a detached thread.
    def notification_thread(*, target, **kwargs):
        return Thread(target=track_callback(target, "notification push"), **kwargs)

    monkeypatch.setattr(notify, "threading", SimpleNamespace(Thread=notification_thread))

    # Workflow dispatch can submit a cloud invocation from a detached thread.
    spawn = workflow._spawn

    def spawn_workflow(fn, *args):
        spawn(track_callback(fn, "workflow dispatch"), *args)

    monkeypatch.setattr(workflow, "_spawn", spawn_workflow)

    def drain():
        deadline = monotonic() + 15
        while True:
            with lock:
                pending = [future for future in submitted if not future.done()]
            if not pending:
                return
            _, overdue = wait(pending, timeout=max(0, deadline - monotonic()))
            if overdue:
                labels = ", ".join(sorted({submitted[future] for future in overdue}))
                pytest.fail(f"Workspace background work exceeded 15 seconds: {labels}")

    yield drain
    drain()


@pytest.fixture(autouse=True)
def inline_conversation_effects(drain_workspace_executors, monkeypatch):
    """Keep background conversation effects within the current test's fixtures."""
    from app.read_composition import _effects

    real_submit = _effects.submit
    monkeypatch.setattr(_effects, "submit", lambda effect: effect())
    return real_submit


@pytest.fixture
def observed_appends(monkeypatch):
    from app.infrastructure.postgres.conversations import PostgresMessages

    append = PostgresMessages.append
    appended = []

    def record(self, message):
        appended.append(message.id)
        return append(self, message)

    monkeypatch.setattr(PostgresMessages, "append", record)
    return appended


@pytest.fixture
def client():
    """FastAPI test client."""
    return TestClient(app)


@pytest.fixture
def db():
    """Direct database session for test setup/assertions."""
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def workspace(client, db):
    """Create a workspace and return its details (id, slug, token)."""
    resp = client.post("/v1/workspaces", json={
        "name": "Test Workspace",
        "agent_name": "agent-alpha",
        "creator_email": "test@example.com",
    })
    assert resp.status_code == 200
    data = resp.json()["data"]
    # Most legacy workspace tests use a shared starter agent; make sharing explicit.
    from app.services.access_model import get_or_create_builtin_groups, create_grant
    everyone = get_or_create_builtin_groups(db, data['workspaceId'])['everyone']
    create_grant(db, data['workspaceId'], resource_kind='agent', resource_id='agent-alpha',
                 grantee_kind='group', grantee_id=everyone.id, rights=['act'], granted_by='test@example.com')
    db.commit()
    return {
        "id": data["workspaceId"],
        "slug": data["slug"],
        "name": "Test Workspace",
        "token": data["token"],
        "channel": data["channel"],
    }


def acting_api(workspace_id, email="test@example.com", role="owner"):
    """Yumi's in-process API client working for `email`, who is made a member
    of the workspace with `role` (default: the creator's owner role)."""
    from app.firebase_auth import config
    from app.models import User, WorkspaceMembership
    from app.services.yumi import WorkspaceApi
    if not config.WORKSPACE_SESSION_SECRET:
        config.WORKSPACE_SESSION_SECRET = "test-session-secret-at-least-32-bytes"
    db = TestingSessionLocal()
    try:
        user = db.query(User).filter(User.email == email).first()
        if user is None:
            user = User(email=email)
            db.add(user)
            db.flush()
        if not db.query(WorkspaceMembership).filter_by(workspace_id=workspace_id, user_id=user.id).first():
            db.add(WorkspaceMembership(workspace_id=workspace_id, user_id=user.id, role=role))
        db.commit()
    finally:
        db.close()
    return WorkspaceApi(workspace_id, email)


@pytest.fixture(autouse=True)
def _restore_session_secret():
    from app.firebase_auth import config
    saved = config.WORKSPACE_SESSION_SECRET
    yield
    config.WORKSPACE_SESSION_SECRET = saved
