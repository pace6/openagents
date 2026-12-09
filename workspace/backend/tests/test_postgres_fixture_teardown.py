import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.models import Workspace
from app.services import notify, push
from tests.postgres_helpers import _clear_postgres_tables
from tests.postgres_helpers import worker_pg as pg  # noqa: F401


pytest_plugins = ("pytester",)


@pytest.fixture
def pending_push():
    return SimpleNamespace(release=Event(), sent=[], id=None)


@pytest.fixture
def drain_workspace_executors(drain_workspace_executors, pending_push):
    def drain():
        pending_push.release.set()
        drain_workspace_executors()
        if pending_push.id is not None:
            assert pending_push.sent == [pending_push.id]

    return drain


def test_postgres_teardown_delivers_a_queued_push_before_clearing_its_row(db, monkeypatch, pending_push):
    workspace = Workspace(name="Push teardown")
    db.add(workspace)
    db.flush()
    send = notify._send

    def send_on_teardown(snapshot):
        assert pending_push.release.wait(3), "the PostgreSQL fixture never drained the queued push"
        send(snapshot)

    monkeypatch.setattr(notify, "_send", send_on_teardown)
    monkeypatch.setattr(push, "fanout_for_notification", lambda snapshot: pending_push.sent.append(snapshot["id"]))
    record = notify.notify(
        db, str(workspace.id), source="system:approval", title="Approval requested", message="Review this request",
        priority="high", reason="approval", recipient_email="reviewer@example.test",
    )
    pending_push.id = record.id
    db.commit()
    assert pending_push.sent == []


def test_cleanup_clears_rows_a_delete_trigger_would_keep(db, pg, postgres_scratch):
    """PostgreSQL fixture cleanup preserves the TRUNCATE behavior for guarded tables."""
    _, schema = postgres_scratch
    workspace = Workspace(name="Keep on delete")
    db.add(workspace)
    db.commit()
    quote = pg.dialect.identifier_preparer.quote_identifier
    workspaces = f"{quote(schema)}.workspaces"
    function = f"{quote(schema)}.skip_fixture_delete"
    with pg.begin() as conn:
        conn.exec_driver_sql(f"""
            CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RETURN NULL;
            END;
            $$;
            CREATE TRIGGER skip_fixture_delete BEFORE DELETE ON {workspaces}
            FOR EACH ROW EXECUTE FUNCTION {function}()
        """)

    try:
        with pg.begin() as conn:
            _clear_postgres_tables(conn, schema)
        with pg.connect() as observer:
            assert observer.exec_driver_sql(f"SELECT COUNT(*) FROM {workspaces}").scalar_one() == 0
    finally:
        with pg.begin() as conn:
            conn.exec_driver_sql(f"DROP TRIGGER skip_fixture_delete ON {workspaces}")
            conn.exec_driver_sql(f"DROP FUNCTION {function}()")


@pytest.fixture
def child_pytester(pytester, monkeypatch):
    """Start a child with the Workspace fixtures and without third-party plugins."""
    backend = str(Path(__file__).resolve().parents[1])
    monkeypatch.setenv("PYTHONPATH", backend, prepend=os.pathsep)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    pytester.makeconftest("""
        import pytest
        from fastapi import FastAPI

        from app import models
        from tests.conftest import bind_inactive_database

        @pytest.fixture(scope="session")
        def integration_app():
            # These children use real fixture bindings and executors without serving HTTP.
            bind_inactive_database()
            return FastAPI()
    """)
    return pytester


def test_finished_worker_failure_is_reported_and_the_next_case_sees_no_row(child_pytester):
    """Run a failing teardown and the next case in a single isolated schema."""
    child_pytester.makepyfile("""
        from sqlalchemy import select

        from app.database import SessionLocal
        from app.models import Workspace
        from tests.postgres_helpers import worker_pg as pg

        def test_worker_fails_after_commit(inline_conversation_effects):
            def write_then_fail():
                with SessionLocal() as session:
                    session.add(Workspace(name="Committed before failure"))
                    session.commit()
                raise RuntimeError("worker failure after committing a row")

            inline_conversation_effects(write_then_fail)

        def test_next_fixture_has_no_row(db):
            assert db.scalars(select(Workspace)).all() == []
    """)
    result = child_pytester.runpytest_subprocess("-p", "tests.conftest", "-p", "no:cacheprovider",
                                               "--tb=short", "-q", timeout=35)
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines([
        "*ERROR at teardown of test_worker_fails_after_commit*",
        "*RuntimeError: worker failure after committing a row*",
    ])


@pytest.mark.parametrize("entry", ["postgres", "root"])
def test_drain_timeout_exits_with_the_live_workers_bindings_intact(child_pytester, pg, entry):
    """The failing child run leaves SQL cleanup and binding restoration alone."""
    child_schema = child_pytester.path / "child-schema"
    imports = "from tests.postgres_helpers import worker_pg as pg" if entry == "postgres" else ""
    child_pytester.makepyfile(f'''{imports}
import atexit
from concurrent.futures import wait
from pathlib import Path
from threading import Event

from sqlalchemy import event
from sqlalchemy.engine import Engine

from app.database import SessionLocal, get_db
from app.services import notify
from tests import conftest


def test_live_worker(postgres_scratch, integration_app, monkeypatch):
    _, schema = postgres_scratch
    Path("child-schema").write_text(schema, encoding="ascii")

    def observe_sql(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(("TRUNCATE", "DELETE FROM", "DROP SCHEMA")):
            print("DATABASE CLEANUP:", statement.split()[0])

    event.listen(Engine, "before_cursor_execute", observe_sql)
    worker_binding = SessionLocal.kw["bind"]
    request_binding = conftest.TestingSessionLocal.kw["bind"]
    dependency = integration_app.dependency_overrides[get_db]

    @atexit.register
    def report_bindings():
        if (SessionLocal.kw["bind"] is worker_binding
                and conftest.TestingSessionLocal.kw["bind"] is request_binding
                and integration_app.dependency_overrides.get(get_db) is dependency):
            print("DATABASE BINDINGS PRESERVED")

    started = Event()
    release = Event()

    def live_push():
        with SessionLocal() as session:
            session.connection()
            started.set()
            release.wait()

    def expire_drain(futures, timeout):
        print("WAITING FOR TRACKED WORK")
        return wait(futures, timeout=0)

    notify.threading.Thread(target=live_push, daemon=True).start()
    assert started.wait(5)
    monkeypatch.setattr(conftest, "wait", expire_drain)


def test_a_later_case_is_never_started():
    print("LATER CASE STARTED")
''')
    try:
        result = child_pytester.runpytest_subprocess("-p", "tests.conftest", "-p", "no:cacheprovider",
                                                   "--tb=short", "-qs", timeout=35)
        output = result.stdout.str() + result.stderr.str()
        assert result.ret == 1, output
        assert "Exit: Workspace background work exceeded 15 seconds: notification push (test_live_worker.<locals>.live_push)" in output
        assert "DATABASE BINDINGS PRESERVED" in output
        assert output.count("WAITING FOR TRACKED WORK") == 1
        assert "DATABASE CLEANUP:" not in output
        assert "LATER CASE STARTED" not in output
        assert "ExceptionGroup" not in output and "ERROR at teardown" not in output
    finally:
        # Only the parent harness removes the schema after its child and worker have exited.
        if child_schema.exists():
            schema = child_schema.read_text(encoding="ascii")
            assert schema.startswith("workspace_test_") and schema.isidentifier()
            with pg.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
