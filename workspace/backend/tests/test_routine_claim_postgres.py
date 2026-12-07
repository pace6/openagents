"""Verify the persisted due predicate against concurrent PostgreSQL writers."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

from sqlalchemy.orm import Session

from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.models import RoutineRecord
from tests.characterization_helpers import saved
from tests.postgres_helpers import pg  # noqa: F401
from tests.scheduler_helpers import make_due, new_routine


def test_conditional_claim_allows_only_one_postgres_writer(client, db, pg, workspace):
    routine_id = saved(new_routine(client, workspace))["id"]
    make_due(db, RoutineRecord, routine_id, "next_fires_at")
    now = datetime.now(timezone.utc)
    next_fire = now + timedelta(minutes=60)
    both_read_due = Barrier(2, timeout=5)

    def claim():
        with Session(pg, autoflush=False) as session, open_routine_scope(session, workspace["id"]):
            store = PostgresRoutines()
            candidate, = store.due(now)
            assert candidate.id == routine_id
            both_read_due.wait()
            won = store.claim_due(candidate.id, now, next_fire)
            session.commit()
            return won

    with ThreadPoolExecutor(max_workers=2) as writers:
        first, second = writers.submit(claim), writers.submit(claim)
        assert sorted([first.result(timeout=10), second.result(timeout=10)]) == [False, True]

    with Session(pg) as reader:
        assert reader.get(RoutineRecord, routine_id).next_fires_at == next_fire
