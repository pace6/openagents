"""Routine storage and event readback in the caller's shared session."""

from sqlalchemy import or_, select

from app.business.routine_schedule import RoutineSchedule
from app.business.routines import Routine, RoutineFire, RoutineReply, SourceRoom
from app.infrastructure.postgres.conversations import _scope_state
from app.models import Channel, RoutineRecord, WorkspaceMember
from app.services.event_store import (
    BetweenTimes, EventMatch, ExactTarget, Latest, Order, Projection, RoutineFire as FireRelation, Since, WorkspaceEvents,
)
from app.services.personal_assistant import is_yumi


def _store():
    return _scope_state.get().store


def _routine(row):
    return Routine(row.id, str(row.workspace_id), row.name, row.message, row.context,
                   RoutineSchedule(row.schedule_hour, row.schedule_minute, row.schedule_days, row.schedule_interval_minutes),
                   row.created_by, row.channel_name, row.next_fires_at, row.source_channel_name,
                   row.thread_id, row.status, row.timezone, row.last_fired_at, row.created_at)


def _fields(routine):
    return {
        "name": routine.name, "message": routine.message, "context": routine.context,
        "schedule_hour": routine.schedule.hour, "schedule_minute": routine.schedule.minute,
        "schedule_days": routine.schedule.days, "schedule_interval_minutes": routine.schedule.interval_minutes,
        "created_by": routine.created_by, "channel_name": routine.channel_name,
        "source_channel_name": routine.source_channel_name, "thread_id": routine.thread_id,
        "status": routine.status, "next_fires_at": routine.next_fires_at,
    }


class PostgresRoutines:
    def get(self, routine_id, *, scoped=True):
        store = _store()
        query = select(RoutineRecord).where(RoutineRecord.id == routine_id)
        if scoped:
            query = query.where(RoutineRecord.workspace_id == store.workspace_id)
        row = store.db.execute(query).scalar_one_or_none()
        return _routine(row) if row is not None else None

    def lock_for_edit(self, routine_id):
        store = _store()
        # UPDATE of the agreement's non-key columns takes this same lock.
        store.db.execute(select(RoutineRecord.id).where(
            RoutineRecord.id == routine_id, RoutineRecord.workspace_id == store.workspace_id,
        ).with_for_update(key_share=True)).scalar_one_or_none()

    def lock_for_run(self, routine_id):
        store = _store()
        row = store.db.execute(select(RoutineRecord).where(
            RoutineRecord.id == routine_id, RoutineRecord.workspace_id == store.workspace_id,
        ).with_for_update()).scalar_one_or_none()
        return _routine(row) if row is not None else None

    def save(self, routine, *, previous=None):
        db = _store().db
        fields = _fields(routine)
        if previous is None:
            db.add(RoutineRecord(id=routine.id, workspace_id=routine.workspace, **fields))
            return
        row = db.get(RoutineRecord, routine.id)
        for name, old in _fields(previous).items():
            if fields[name] != old:
                setattr(row, name, fields[name])

    def list(self, status, channel):
        store = _store()
        state = RoutineRecord.status == status if status else RoutineRecord.status != "cancelled"
        query = select(RoutineRecord).where(RoutineRecord.workspace_id == store.workspace_id, state)
        if channel:
            query = query.where(or_(RoutineRecord.source_channel_name == channel, RoutineRecord.channel_name == channel))
        return [_routine(row) for row in store.db.scalars(query.order_by(RoutineRecord.next_fires_at.asc()))]

    def for_source_room(self, channel):
        store = _store()
        query = select(RoutineRecord).where(
            RoutineRecord.workspace_id == store.workspace_id,
            RoutineRecord.source_channel_name == channel, RoutineRecord.status != "cancelled",
        ).order_by(RoutineRecord.created_at)
        return [_routine(row) for row in store.db.scalars(query)]

    def runs(self, routine, limit):
        store = _store()
        fires = store.read_messages(WorkspaceEvents(), Latest(limit),
                                    EventMatch(source="system:routine", relation=FireRelation(routine.id)))
        result = []
        for fire in fires:
            # Every fire in the shared queue closes the preceding run's reply window.
            room = ExactTarget(fire.target)
            next_fire = next(iter(store.read_events(
                room, Since(fire.timestamp, 1, Order.OLDEST_BY_TIME, inclusive=False),
                EventMatch(source="system:routine"), Projection.TIMESTAMP,
            )), None)
            agent = (fire.payload or {}).get("routine_agent", routine.created_by).removeprefix("openagents:")
            window = (BetweenTimes(fire.timestamp, next_fire, 100, Order.NEWEST_BY_TIME) if next_fire is not None
                      else Since(fire.timestamp, 100, Order.NEWEST_BY_TIME, inclusive=False))
            replies = store.read_messages(room, window, EventMatch(source=f"openagents:{agent}"))
            result.append(RoutineFire(fire.id, fire.timestamp, fire.target.removeprefix("channel/"), next_fire,
                                      [RoutineReply.from_message(reply.payload, reply.metadata_) for reply in replies]))
        return result


class PostgresRoutineAccess:
    def agent(self, name):
        store = _store()
        return store.db.get(WorkspaceMember, (store.workspace_id, name)) is not None

    def personal_agent(self, name):
        store = _store()
        return is_yumi(store.db, store.workspace_id, name)

    def source_room(self, name):
        store = _store()
        row = store.db.execute(select(Channel.name, Channel.status).where(
            Channel.workspace_id == store.workspace_id, Channel.name == name,
        )).one_or_none()
        return SourceRoom(row.name, row.status) if row is not None else None
