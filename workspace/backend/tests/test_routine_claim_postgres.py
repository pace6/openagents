"""Verify the persisted due predicate against concurrent PostgreSQL writers."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

from sqlalchemy.orm import Session

from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.models import RoutineRecord, Workspace
from tests.postgres_helpers import pg  # noqa: F401


def test_conditional_claim_allows_only_one_postgres_writer(db, pg):
    """Routines.claim_due conditionally updates one committed due row across concurrent connections."""
    now = datetime.now(timezone.utc)
    next_fire = now + timedelta(minutes=60)
    workspace = Workspace(name="claim fixture")
    db.add(workspace)
    db.flush()
    routine_id = "concurrent"
    db.add(RoutineRecord(id=routine_id, workspace_id=workspace.id, name="Check", message="Task",
                         channel_name="routines:agent-alpha", created_by="agent-alpha", status="active",
                         schedule_interval_minutes=60, next_fires_at=now - timedelta(seconds=1)))
    db.commit()
    workspace_id = workspace.id
    both_ready = Barrier(2, timeout=5)

    def claim():
        with Session(pg, autoflush=False) as session, open_routine_scope(session, workspace_id):
            store = PostgresRoutines()
            both_ready.wait()
            won = store.claim_due(routine_id, now, next_fire)
            session.commit()
            return won

    with ThreadPoolExecutor(max_workers=2) as writers:
        first, second = writers.submit(claim), writers.submit(claim)
        assert sorted([first.result(timeout=10), second.result(timeout=10)]) == [False, True]

    with Session(pg) as reader:
        assert reader.get(RoutineRecord, routine_id).next_fires_at == next_fire
