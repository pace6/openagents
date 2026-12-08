"""Routine storage and event readback in the caller's shared session."""

from contextlib import contextmanager

from sqlalchemy import or_, select, update
from sqlalchemy.orm.attributes import flag_dirty, flag_modified

from app.business.routine_schedule import StoredSchedule
from app.business.routines import QueueHistory, Routine, RoutineFire, RoutineReply, SourceRoom, TimedReply
from app.infrastructure.postgres.conversations import _scope_state, open_read_scope
from app.models import Channel, RoutineRecord, Workspace, WorkspaceMember
from app.services.event_store import (
    BetweenTimes, Channel as EventChannel, ChatKind, EventMatch, EventStore, ExactTarget, Latest, Order, POSTED,
    Projection, RoutineFire as FireRelation, Service, Since, WorkspaceEvents,
)
from app.services.personal_assistant import is_yumi


def _store():
    return _scope_state.get().store


class RoutineRequestScope:
    def __init__(self, db):
        self.db = db

    def workspace(self, workspace_id):
        return self.db.get(Workspace, workspace_id)


@contextmanager
def open_routine_scope(db, workspace_id):
    with open_read_scope(db, workspace_id):
        yield RoutineRequestScope(db)


def _routine(row):
    stored = StoredSchedule(row.schedule_hour, row.schedule_minute, row.schedule_days, row.schedule_interval_minutes)
    return Routine(row.id, str(row.workspace_id), row.name, row.message, row.context,
                   stored.effective(), row.created_by, row.channel_name, row.next_fires_at, row.source_channel_name,
                   row.thread_id, row.status, row.timezone, row.last_fired_at, row.created_at, stored_schedule=stored)


def _fields(routine):
    schedule = routine.schedule_fields
    return {
        "name": routine.name, "message": routine.message, "context": routine.context,
        "schedule_hour": schedule.hour, "schedule_minute": schedule.minute,
        "schedule_days": schedule.days, "schedule_interval_minutes": schedule.interval_minutes,
        "created_by": routine.created_by, "channel_name": routine.channel_name,
        "source_channel_name": routine.source_channel_name, "thread_id": routine.thread_id,
        "status": routine.status, "next_fires_at": routine.next_fires_at,
        "timezone": routine.timezone or "UTC",
    }


class PostgresRoutines:
    def get(self, routine_id):
        store = _store()
        row = store.db.execute(select(RoutineRecord).where(
            RoutineRecord.workspace_id == store.workspace_id, RoutineRecord.id == routine_id,
        )).scalar_one_or_none()
        return _routine(row) if row is not None else None

    def for_cancel(self, routine_id):
        store = _store()
        row = store.db.scalars(select(RoutineRecord).where(RoutineRecord.id == routine_id)).one_or_none()
        return _routine(row) if row is not None else None

    def lock_for_run(self, routine_id):
        store = _store()
        row = store.db.execute(select(RoutineRecord).where(
            RoutineRecord.id == routine_id, RoutineRecord.workspace_id == store.workspace_id,
        ).with_for_update()).scalar_one_or_none()
        return _routine(row) if row is not None else None

    def save(self, routine, *, previous=None, supplied=()):
        store = _store()
        db = store.db
        assert routine.workspace == store.workspace_id
        fields = _fields(routine)
        if previous is None:
            db.add(RoutineRecord(id=routine.id, workspace_id=routine.workspace, **fields))
            return
        row = db.execute(select(RoutineRecord).where(
            RoutineRecord.workspace_id == store.workspace_id, RoutineRecord.id == routine.id,
        )).scalar_one()
        for name, old in _fields(previous).items():
            if fields[name] != old:
                setattr(row, name, fields[name])
                flag_modified(row, name)
        if supplied:
            # Notice the supplied assignment without putting an unchanged
            # column in the UPDATE against a newer committed version of the row.
            flag_dirty(row)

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

    def due(self, now):
        db = _store().db
        return [_routine(row) for row in db.scalars(select(RoutineRecord).where(
            RoutineRecord.status == "active", RoutineRecord.next_fires_at <= now,
        ).limit(50))]

    def claim_due(self, routine_id, now, next_fire):
        result = _store().db.execute(update(RoutineRecord).where(
            RoutineRecord.id == routine_id, RoutineRecord.status == "active", RoutineRecord.next_fires_at <= now,
        ).values(next_fires_at=next_fire).execution_options(synchronize_session=False))
        return result.rowcount != 0

    def latest_fire(self, workspace, room):
        store = EventStore(_store().db, workspace, Service())
        fire = next(iter(store.read_messages(EventChannel(room), Latest(1, Order.NEWEST_BY_TIME),
                                             EventMatch(source="system:routine"))), None)
        return int(fire.timestamp or 0) if fire is not None else None

    def answered(self, workspace, room, agent, after):
        store = EventStore(_store().db, workspace, Service())
        return store.read_events(EventChannel(room), Since(after, inclusive=False),
                                 EventMatch(type=POSTED, source=f"openagents:{agent}", chat=ChatKind.EXACT),
                                 Projection.EXISTS)

    def recent_runs(self, workspace, room, agent):
        store = EventStore(_store().db, workspace, Service())
        target = ExactTarget(f"channel/{room}")
        fires = tuple(store.read_events(target, Latest(8, Order.NEWEST_BY_TIME),
                                        EventMatch(type=POSTED, source="system:routine"), Projection.TIMESTAMP))
        if not fires:
            return QueueHistory((), ())
        replies = store.read_messages(target, Since(fires[-1], order=Order.OLDEST_BY_TIME, inclusive=False),
                                      EventMatch(source=f"openagents:{agent}"))
        return QueueHistory(fires, tuple(TimedReply(row.timestamp, RoutineReply.from_message(row.payload, row.metadata_))
                                         for row in replies))

    def stamp_fire(self, routine_id, when):
        _store().db.execute(update(RoutineRecord).where(RoutineRecord.id == routine_id).values(last_fired_at=when))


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
