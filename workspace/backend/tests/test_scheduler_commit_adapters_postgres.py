"""Scheduler transaction scopes against PostgreSQL without HTTP setup."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.infrastructure.postgres.conversations import PostgresUnitOfWork
from app.infrastructure.postgres.routines import open_routine_scope
from app.models import EventRecord, RoutineRecord
from app.services import poll_queries
from tests.postgres_helpers import pg  # noqa: F401
from tests.scheduler_helpers import delivery  # noqa: F401
from tests.test_scheduler_adapters import message, networks, routine_row  # noqa: F401


NOW = datetime(2026, 12, 8, 5, tzinfo=timezone.utc)


@contextmanager
def reject_write(engine, table, when, condition, *, deferred=False):
    """A real trigger fault in the fixture's private PostgreSQL schema."""
    with engine.begin() as conn:
        conn.exec_driver_sql("""
            CREATE FUNCTION deny_scheduler_write() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'test rejected scheduler write';
            END;
            $$
        """)
        timing = "CONSTRAINT TRIGGER deny_scheduler_write AFTER" if deferred else "TRIGGER deny_scheduler_write BEFORE"
        deferral = "DEFERRABLE INITIALLY DEFERRED" if deferred else ""
        conn.exec_driver_sql(f"""
            CREATE {timing} {when} ON {table} {deferral}
            FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION deny_scheduler_write()
        """)
    try:
        yield
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP TRIGGER deny_scheduler_write ON {table}")
            conn.exec_driver_sql("DROP FUNCTION deny_scheduler_write()")


@pytest.mark.parametrize("at_commit", [False, True], ids=["stamp-rejected", "commit-rejected"])
def test_routine_fire_rollback_keeps_prior_claim_and_discards_event_effects(db, pg, networks, monkeypatch, delivery,
                                                                           at_commit):
    """UnitOfWork.rollback recovers a failed post transaction without undoing the committed claim."""
    here, _ = networks
    due = NOW + timedelta(minutes=30)
    db.add(routine_row(here, "routine", next_fires_at=due))
    db.commit()
    cached = {}
    monkeypatch.setattr(poll_queries.cache, "get_bytes", cached.get)
    monkeypatch.setattr(poll_queries.cache, "set_bytes", lambda key, value, _ttl: cached.update({key: value}))
    before_head = poll_queries.poll_generation(here)
    before_effects = {name: list(value) for name, value in vars(delivery).items()}

    with open_routine_scope(db, here):
        work = PostgresUnitOfWork(schedule=None)
        work.open()
        work.write()
        db.add(message(here, "routine-post", 1, "system:routine", "Routine"))
        db.flush()
        with Session(pg) as reader:
            assert reader.get(EventRecord, "routine-post") is None
            assert reader.get(RoutineRecord, "routine").last_fired_at is None

        with reject_write(pg, "routines", "UPDATE", "NEW.last_fired_at IS NOT NULL", deferred=at_commit):
            with pytest.raises(DBAPIError, match="test rejected scheduler write"):
                db.execute(update(RoutineRecord).where(RoutineRecord.id == "routine").values(last_fired_at=NOW))
                work.commit()
            work.rollback()

    assert db.is_active and not db.in_transaction()
    with Session(pg) as reader:
        assert reader.get(EventRecord, "routine-post") is None
        stored = reader.get(RoutineRecord, "routine")
        assert (stored.next_fires_at, stored.last_fired_at) == (due, None)
    assert vars(delivery) == before_effects
    assert poll_queries.poll_generation(here) == before_head
