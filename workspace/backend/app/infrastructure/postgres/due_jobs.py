"""Keep the due pass's carried writes and transaction recovery in its session."""

from contextlib import contextmanager

from sqlalchemy.exc import PendingRollbackError

from app.database import SessionLocal
from app.infrastructure.postgres.routines import open_routine_scope
from app.infrastructure.postgres.watches import open_watch_scope


class PostgresDueTick:
    def __init__(self, db):
        self.db = db
        self.recovered_watch_failure: PendingRollbackError | None = None

    @contextmanager
    def watch_expiry(self, *, protect_timer_writes):
        try:
            with open_watch_scope(self.db, protect_timer_writes=protect_timer_writes):
                yield
        except PendingRollbackError as exc:
            if protect_timer_writes and self.db.is_active:
                self.recovered_watch_failure = exc
            raise

    def finish(self):
        self.db.commit()
        if self.recovered_watch_failure is not None:
            raise self.recovered_watch_failure


class PostgresDuePassWork:
    @contextmanager
    def open(self):
        with SessionLocal() as db, open_routine_scope(db, None):
            yield PostgresDueTick(db)
