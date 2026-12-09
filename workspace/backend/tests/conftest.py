# -*- coding: utf-8 -*-
"""
Test fixtures for the workspace backend.

Uses a private SQLite database per test so request and worker sessions can
share committed state without sharing a connection or transaction.
"""

from concurrent.futures import Future, wait
from contextlib import ExitStack, contextmanager
import os
from shutil import copyfile
from threading import Lock, Thread
from time import monotonic
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import URL, create_engine, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker


def pytest_addoption(parser):
    parser.addoption("--run-liveness", action="store_true", help="include opt-in liveness tests")


def pytest_collection_modifyitems(config, items):
    from tests.sqlite_removed import SQLITE_REMOVED

    for item in items:
        if (place := SQLITE_REMOVED.get(item.nodeid)) is not None:
            item.add_marker(pytest.mark.skip(reason=f"sqlite-removed: {place}"))
    if config.getoption("--run-liveness"):
        return
    liveness = [item for item in items if item.get_closest_marker("liveness")]
    if liveness:
        items[:] = [item for item in items if not item.get_closest_marker("liveness")]
        config.hook.pytest_deselected(items=liveness)


def _refuse_database_connection():
    raise RuntimeError("No test database is bound to SessionLocal")


_inactive_database = None
background_stopping = False


def bind_inactive_database():
    from app import database

    global _inactive_database
    _inactive_database = create_engine("sqlite://", creator=_refuse_database_connection)
    # The app has no SQLite support. The SQLite test schema needs the two
    # PostgreSQL column types compiled to types SQLite has.
    from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler
    SQLiteTypeCompiler.visit_JSONB = lambda self, type_, **kw: "JSON"
    SQLiteTypeCompiler.visit_UUID = lambda self, type_, **kw: "TEXT"
    database.engine = _inactive_database
    database.SessionLocal.configure(bind=_inactive_database)


@pytest.fixture(scope="session")
def integration_app():
    bind_inactive_database()

    from app.main import app

    return app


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


def sqlite_test_engine(path):
    engine = create_engine(URL.create("sqlite", database=str(path)))
    event.listen(engine, "connect", _set_sqlite_pragma)
    event.listen(engine, "before_cursor_execute", _rewrite_pg_to_sqlite, retval=True)
    return engine


@pytest.fixture(scope="session")
def sqlite_schema_template(tmp_path_factory, integration_app):
    from app.database import Base

    path = tmp_path_factory.mktemp("workspace-schema") / "workspace.sqlite"
    engine = sqlite_test_engine(path)
    try:
        # Keep the template in rollback-journal mode so its closed main file
        # contains the whole schema. Only the per-test copies use WAL.
        Base.metadata.create_all(bind=engine)
    finally:
        engine.dispose()
    return path


TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False)
_POSTGRES_TIMEOUT_MS = 10_000


@contextmanager
def postgres_test_schema(uri, *, statement_timeout_ms=None):
    """Open a private schema with bounded waits on the administrative connection."""
    schema = "workspace_test_" + uuid.uuid4().hex
    admin_options = f"-clock_timeout={_POSTGRES_TIMEOUT_MS} -cstatement_timeout={_POSTGRES_TIMEOUT_MS}"
    admin = create_engine(uri, connect_args={"options": admin_options})
    assert admin.dialect.name == "postgresql"
    try:
        with admin.begin() as conn:
            # Concurrent workers can both try to create the database-wide extension.
            try:
                conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('workspace-test-pg-trgm'))"))
            except DBAPIError as error:
                if getattr(error.orig, "pgcode", None) in {"55P03", "57014"}:
                    raise RuntimeError("Timed out after 10 seconds waiting for the PostgreSQL test pg_trgm setup lock") from error
                raise
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public"))
            conn.execute(text(f"CREATE SCHEMA {schema}"))
        try:
            options = f"-csearch_path={schema},public"
            if statement_timeout_ms is not None:
                options += f" -cstatement_timeout={statement_timeout_ms}"
            scratch = create_engine(uri, connect_args={"options": options})
            try:
                yield scratch, schema
            finally:
                if not background_stopping:
                    scratch.dispose()
        finally:
            if not background_stopping:
                with admin.begin() as conn:
                    conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    finally:
        if not background_stopping:
            admin.dispose()


@pytest.fixture(scope="module")
def postgres_scratch(integration_app):
    from app.database import Base

    uri = os.getenv("OPENAGENTS_TEST_POSTGRES_SCRATCH_URL")
    if not uri:
        pytest.skip("set OPENAGENTS_TEST_POSTGRES_SCRATCH_URL to run PostgreSQL checks")
    with postgres_test_schema(uri, statement_timeout_ms=_POSTGRES_TIMEOUT_MS) as (scratch, schema):
        Base.metadata.create_all(scratch, checkfirst=False)
        yield scratch, schema


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


def _background_errors(jobs):
    failures = []
    for future, (label, name) in jobs:
        if not future.cancelled() and (error := future.exception()) is not None:
            error.add_note(f"Workspace background job: {label} ({name})")
            failures.append(error)
    return BaseExceptionGroup("Workspace background work failed", failures) if failures else None


@pytest.fixture(autouse=True)
def setup_database(request, tmp_path, integration_app, sqlite_schema_template):
    """Bind the app to a private SQLite copy, or to a fresh PostgreSQL schema for a
    case marked `postgres` (its scenario's code exists only as PostgreSQL SQL)."""
    from app.database import Base, SessionLocal, get_db

    postgres = request.node.get_closest_marker("postgres") is not None
    with ExitStack() as stack:
        if postgres:
            uri = os.getenv("OPENAGENTS_TEST_POSTGRES_SCRATCH_URL")
            if not uri:
                pytest.skip("set OPENAGENTS_TEST_POSTGRES_SCRATCH_URL to run this case on PostgreSQL")
            engine, _ = stack.enter_context(postgres_test_schema(uri, statement_timeout_ms=_POSTGRES_TIMEOUT_MS))
            Base.metadata.create_all(engine, checkfirst=False)
        else:
            path = tmp_path / "workspace.sqlite"
            copyfile(sqlite_schema_template, path)
            engine = sqlite_test_engine(path)
            with engine.connect() as connection:
                assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"

        request_binding = pytest.MonkeyPatch()
        request_binding.setitem(integration_app.dependency_overrides, get_db, override_get_db)
        TestingSessionLocal.configure(bind=engine)
        SessionLocal.configure(bind=engine)
        try:
            yield
        finally:
            if not background_stopping:
                TestingSessionLocal.configure(bind=None)
                SessionLocal.configure(bind=_inactive_database)
                request_binding.undo()
                if not postgres:
                    engine.dispose()
                    path.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def drain_workspace_executors(setup_database, monkeypatch):
    """Wait for tracked work and raise any failures, including from follow-ups."""
    from app.business.network_events import MESSAGE_POSTED, WorkspaceEvents
    from app.read_composition import _effects
    from app.services import hosted_agents, notify, workflow
    from app.services.cloud_agent import _cloud_executor, _followup_executor

    opaque_messages = []
    record_network_event = WorkspaceEvents.record_network_event

    def check_opaque_event(self, actor, envelope):
        if envelope.type == MESSAGE_POSTED:
            opaque_messages.append(envelope.id)
        return record_network_event(self, actor, envelope)

    monkeypatch.setattr(WorkspaceEvents, "record_network_event", check_opaque_event)

    submitted = {}
    lock = Lock()

    def remember(future, label, fn):
        name = getattr(fn, "__qualname__", type(fn).__qualname__)
        with lock:
            submitted[future] = (label, name)

    def track(submit, label):
        def wrapped(fn, *args, **kwargs):
            future = submit(fn, *args, **kwargs)
            remember(future, label, fn)
            return future
        return wrapped

    for executor, label in ((_cloud_executor, "cloud invocation"),
                            (_followup_executor, "cloud follow-up"),
                            (_effects, "conversation effect")):
        monkeypatch.setattr(executor, "submit", track(executor.submit, label))

    def track_callback(fn, label):
        finished = Future()
        remember(finished, label, fn)

        def wrapped(*args, **kwargs):
            try:
                result = fn(*args, **kwargs)
            except BaseException as error:
                finished.set_exception(error)
            else:
                finished.set_result(result)

        return wrapped

    def thread_factory(label):
        def make_thread(*, target, **kwargs):
            return Thread(target=track_callback(target, label), **kwargs)

        return make_thread

    for service, label in ((notify, "notification push"), (hosted_agents, "hosted agent termination")):
        monkeypatch.setattr(service, "threading", SimpleNamespace(Thread=thread_factory(label)))

    # Workflow dispatch can submit a cloud invocation from a detached thread.
    spawn = workflow._spawn

    def spawn_workflow(fn, *args):
        spawn(track_callback(fn, "workflow dispatch"), *args)

    monkeypatch.setattr(workflow, "_spawn", spawn_workflow)

    def drain(*, timeout=15):
        global background_stopping
        if background_stopping:
            return
        deadline = monotonic() + timeout
        while True:
            with lock:
                pending = [future for future in submitted if not future.done()]
            if not pending:
                break
            _, overdue = wait(pending, timeout=max(0, deadline - monotonic()))
            if overdue:
                with lock:
                    work = sorted({submitted[future] for future in overdue})
                background_stopping = True
                names = ", ".join(f"{label} ({name})" for label, name in work)
                pytest.exit(f"Workspace background work exceeded {timeout} seconds: {names}", returncode=1)

        with lock:
            completed = {future: name for future, name in submitted.items() if future.done()}
            for future in completed:
                del submitted[future]

        errors = _background_errors(completed.items())
        if errors is not None:
            raise errors

    yield drain
    if not background_stopping:
        drain()
        assert not opaque_messages, f"Live messages reached the opaque event operation: {opaque_messages}"


@pytest.fixture(autouse=True)
def inline_conversation_effects(drain_workspace_executors, monkeypatch):
    """Run effects inline by default. Return the tracked submit for worker tests."""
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
def client(integration_app):
    """FastAPI test client."""
    from fastapi.testclient import TestClient

    return TestClient(integration_app)


@pytest.fixture
def db():
    """Direct database session for test setup/assertions."""
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        if not background_stopping:
            session.close()


@pytest.fixture
def engine(db):
    """The test database's engine, for a second session that reads only committed rows."""
    return db.get_bind()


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
