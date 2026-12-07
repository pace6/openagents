"""Store one-shot timers in the request or scheduler transaction."""

from sqlalchemy import select

from app.business.scheduling import Timer, TimerCancellation
from app.infrastructure.postgres.conversations import _scope_state
from app.models import TimerRecord


def _timer(row):
    return Timer(row.id, str(row.workspace_id), row.channel_name, row.thread_id, row.created_by,
                 row.message, row.delay_seconds, row.fires_at, row.status, row.created_at)


class PostgresTimers:
    def cancellation_target(self, timer_id):
        db = _scope_state.get().store.db
        row = db.execute(select(TimerRecord.workspace_id, TimerRecord.status).where(TimerRecord.id == timer_id)).one_or_none()
        return TimerCancellation(timer_id, str(row.workspace_id), row.status) if row is not None else None

    def get(self, timer_id):
        store = _scope_state.get().store
        row = store.db.scalars(select(TimerRecord).where(
            TimerRecord.id == timer_id, TimerRecord.workspace_id == store.workspace_id,
        )).one_or_none()
        return _timer(row) if row is not None else None

    def add(self, timer):
        _scope_state.get().store.db.add(TimerRecord(
            id=timer.id, workspace_id=timer.workspace, channel_name=timer.channel, thread_id=timer.thread_id,
            created_by=timer.creator, message=timer.message, delay_seconds=timer.delay, fires_at=timer.fires_at,
        ))

    def active(self, channel):
        store = _scope_state.get().store
        query = select(TimerRecord).where(TimerRecord.workspace_id == store.workspace_id, TimerRecord.status == "active")
        if channel:
            query = query.where(TimerRecord.channel_name == channel)
        return [_timer(row) for row in store.db.scalars(query.order_by(TimerRecord.fires_at.asc()))]

    def due(self, now):
        db = _scope_state.get().store.db
        return [_timer(row) for row in db.scalars(select(TimerRecord).where(
            TimerRecord.status == "active", TimerRecord.fires_at <= now,
        ).limit(50))]

    def set_status(self, timer_id, workspace, status):
        db = _scope_state.get().store.db
        row = db.scalars(select(TimerRecord).where(
            TimerRecord.id == timer_id, TimerRecord.workspace_id == workspace,
        )).one()
        row.status = status
