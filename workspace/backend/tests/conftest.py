# -*- coding: utf-8 -*-
"""
Test fixtures for the workspace backend.

Uses a private SQLite database per test so request and worker sessions can
share committed state without sharing a connection or transaction.
"""

from concurrent.futures import Future, wait
from contextlib import contextmanager
import os
from shutil import copyfile
from threading import Lock, Thread
from time import monotonic
from traceback import format_exception
from types import SimpleNamespace
import uuid
import warnings

import pytest
from sqlalchemy import URL, create_engine, event, text
from sqlalchemy.orm import sessionmaker


def _refuse_database_connection():
    raise RuntimeError("No test database is bound to SessionLocal")


_inactive_database = None
_overdue_jobs = {}


@pytest.fixture(scope="session")
def integration_app():
    from app import database

    # Use the SQLite shims installed by the dev server for the test engine.
    global _inactive_database
    _inactive_database = create_engine("sqlite://", creator=_refuse_database_connection)
    database.install_sqlite_compat()
    database.engine = _inactive_database
    database.SessionLocal.configure(bind=_inactive_database)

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


@contextmanager
def postgres_test_schema(uri, *, statement_timeout_ms=None):
    schema = "workspace_test_" + uuid.uuid4().hex
    admin = create_engine(uri)
    assert admin.dialect.name == "postgresql"
    try:
        with admin.begin() as conn:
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
                scratch.dispose()
        finally:
            with admin.begin() as conn:
                conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    finally:
        admin.dispose()


@pytest.fixture(scope="module")
def postgres_scratch(integration_app):
    from app.database import Base

    uri = os.getenv("OPENAGENTS_TEST_POSTGRES_SCRATCH_URL")
    if not uri:
        pytest.skip("set OPENAGENTS_TEST_POSTGRES_SCRATCH_URL to run PostgreSQL checks")
    with postgres_test_schema(uri, statement_timeout_ms=10_000) as (scratch, schema):
        Base.metadata.create_all(scratch, checkfirst=False)
        yield scratch, schema


_public_table_baseline = pytest.StashKey[dict[str, set[str]]]()


def _postgres_public_tables(uri):
    engine = create_engine(uri)
    try:
        with engine.connect() as conn:
            return set(conn.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")))
    finally:
        engine.dispose()


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    # The controller snapshots once, before any xdist worker can create tables.
    if hasattr(session.config, "workerinput"):
        return
    urls = dict.fromkeys(os.getenv(name, "") for name in (
        "OPENAGENTS_TEST_POSTGRES_SCRATCH_URL", "TEST_DATABASE_URL",
    ))
    session.config.stash[_public_table_baseline] = {
        uri: _postgres_public_tables(uri) for uri in urls if uri.startswith("postgresql")
    }


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    snapshots = session.config.stash.get(_public_table_baseline, {})
    leaked = set()
    for uri, original in snapshots.items():
        leaked.update(_postgres_public_tables(uri) - original)
    if leaked:
        if exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        message = "ERROR PostgreSQL tests left tables in public: " + ", ".join(sorted(leaked))
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is None:
            print(message)
        else:
            reporter.write_line("")
            reporter.write_line(message, red=True)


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


def _wait_for_overdue_jobs():
    completed, still_running = wait(_overdue_jobs, timeout=15)
    errors = _background_errors((future, _overdue_jobs.pop(future)) for future in completed)
    if errors is not None:
        warnings.warn(pytest.PytestWarning(
            "The previous test's timed-out background work failed during the grace period:\n"
            + "".join(format_exception(errors)),
        ), stacklevel=2)
    if still_running:
        pytest.exit("The previous test still has background work running", returncode=1)


@pytest.fixture(autouse=True)
def setup_database(tmp_path, monkeypatch, integration_app, sqlite_schema_template):
    from app.database import SessionLocal, get_db

    _wait_for_overdue_jobs()

    path = tmp_path / "workspace.sqlite"
    copyfile(sqlite_schema_template, path)
    engine = sqlite_test_engine(path)
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"

    monkeypatch.setitem(integration_app.dependency_overrides, get_db, override_get_db)
    TestingSessionLocal.configure(bind=engine)
    SessionLocal.configure(bind=engine)
    try:
        yield
    finally:
        TestingSessionLocal.configure(bind=None)
        SessionLocal.configure(bind=_inactive_database)
        engine.dispose()
        # A timed-out worker can still hold the file open on Windows.
        if not _overdue_jobs:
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
        deadline = monotonic() + timeout
        overdue = set()
        while True:
            with lock:
                pending = [future for future in submitted if not future.done()]
            if not pending:
                break
            _, overdue = wait(pending, timeout=max(0, deadline - monotonic()))
            if overdue:
                break

        with lock:
            overdue_labels = sorted({submitted[future][0] for future in overdue})
            completed = {future: name for future, name in submitted.items() if future.done()}
            _overdue_jobs.update((future, name) for future, name in submitted.items() if not future.done())
            for future in completed:
                del submitted[future]
                _overdue_jobs.pop(future, None)

        errors = _background_errors(completed.items())
        if overdue:
            raise pytest.fail.Exception(
                f"Workspace background work exceeded {timeout} seconds: {', '.join(overdue_labels)}",
            ) from errors
        if errors is not None:
            raise errors

    yield drain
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
