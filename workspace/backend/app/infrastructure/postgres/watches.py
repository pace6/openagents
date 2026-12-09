"""Store watches and read the existing Workspace access and subject facts."""

from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import cast

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, SessionTransaction

from app.infrastructure.postgres.access import PostgresSharedEventAccess
from app.business.room_messages import RoomAddress, RoomMessageStaging, RoomPostMessage
from app.business.watches import (
    AgentUse, OriginReaders, RoomRead, SavedWake, SubjectTask, Wake, WakeRefused,
    WatchEnrollment, WatchRecord, WatchSubject, WATCH_SOURCE,
)
from app.models import AgentWatch, Channel, KanbanTask, Workspace, WorkspaceMember
from app.infrastructure.postgres.access_resources import (
    Principal,
    can_use_agent,
    can_view_channel,
    channel_participant_emails,
)
from app.services.guest_identity import is_guest_agent
from app.services.personal_assistant import ACTING_FOR, is_personal_channel
from openagents.core.onm_events import Event
from openagents.core.onm_mods import EventRejected


def _carried_effects(db):
    effects = {}
    for key in ("conversation_caller_effects", "permission_scopes", "poll_head_workspaces",
                "dm_workspaces", "dm_rewrite_workspaces"):
        effects[key] = copy(db.info.get(key))
    for key in ("agent_wakes", "ui_wakes"):
        effects[key] = deepcopy(db.info.get(key))
    notices = db.info.get("message_notices")
    effects["message_notices"] = None if notices is None else {
        message_id: records.copy() for message_id, records in notices.items()
    }
    return effects


@dataclass
class WatchScope:
    db: Session
    viewer: Principal | None = None
    rows: dict[str, AgentWatch] = field(default_factory=dict)
    workspaces: dict[str, Workspace] = field(default_factory=dict)
    protect_timer_writes: bool = False
    expiry_savepoint: SessionTransaction | None = None
    carried_effects: dict = field(default_factory=dict)


_scope: ContextVar[WatchScope] = ContextVar("watch_scope")


@contextmanager
def open_watch_scope(db: Session, *, protect_timer_writes: bool = False):
    scope = WatchScope(db, protect_timer_writes=protect_timer_writes)
    token = _scope.set(scope)
    try:
        yield scope
    finally:
        _scope.reset(token)


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _record(row: AgentWatch) -> WatchRecord:
    return WatchRecord(row.id, WatchEnrollment(
        str(row.workspace_id), row.watcher_agent, row.origin_channel, WatchSubject(row.subject_kind, row.subject),
        row.note, _aware(row.expires_at), row.max_fires,
    ), row.fires, row.status, _aware(row.last_fired_at), _aware(row.created_at))


def _watch_row(watch_id: str) -> AgentWatch | None:
    scope = _scope.get()
    row = scope.rows.get(watch_id)
    if row is None:
        row = scope.db.get(AgentWatch, watch_id)
        if row is not None:
            scope.rows[watch_id] = row
    return row


def _remember(query) -> list[AgentWatch]:
    scope = _scope.get()
    rows = scope.db.scalars(query).all()
    scope.rows.update((row.id, row) for row in rows)
    return rows


def _active(workspace: str):
    return select(AgentWatch).where(AgentWatch.workspace_id == workspace, AgentWatch.status == "active")


class PostgresWatches:
    def get(self, watch_id):
        row = _watch_row(watch_id)
        return _record(row) if row is not None else None

    def find_active(self, enrollment):
        scope = _scope.get()
        row = scope.db.scalars(_active(enrollment.workspace).where(
            AgentWatch.watcher_agent == enrollment.watcher, AgentWatch.origin_channel == enrollment.origin,
            AgentWatch.subject_kind == enrollment.subject.kind, AgentWatch.subject == enrollment.subject.name,
        )).first()
        if row is None:
            return None
        scope.rows[row.id] = row
        return _record(row)

    def active_for(self, workspace, watcher):
        return list(_scope.get().db.scalars(select(AgentWatch.id).where(
            AgentWatch.workspace_id == workspace, AgentWatch.watcher_agent == watcher, AgentWatch.status == "active",
        )))

    def list_active(self, workspace, watcher, origin):
        query = _active(workspace)
        if watcher is not None:
            query = query.where(AgentWatch.watcher_agent == watcher)
        if origin is not None:
            query = query.where(AgentWatch.origin_channel == origin)
        return [_record(row) for row in _remember(query.order_by(AgentWatch.expires_at.asc()))]

    def save(self, enrollment, fires, watch_id=None):
        scope = _scope.get()
        if watch_id is not None:
            row = _watch_row(watch_id)
            row.expires_at = enrollment.expires_at
            row.max_fires = enrollment.max_fires
            row.fires = fires
            row.note = enrollment.note
            return row.id
        row = AgentWatch(
            workspace_id=enrollment.workspace, watcher_agent=enrollment.watcher, origin_channel=enrollment.origin,
            subject_kind=enrollment.subject.kind, subject=enrollment.subject.name, note=enrollment.note,
            expires_at=enrollment.expires_at, max_fires=enrollment.max_fires, fires=fires, status="active",
        )
        scope.db.add(row)
        scope.db.flush()
        scope.rows[row.id] = row
        return row.id

    def matching(self, workspace, origin, sender):
        return [_record(row) for row in _remember(_active(workspace).where(or_(
            (AgentWatch.subject_kind == "thread") & (AgentWatch.subject == origin),
            (AgentWatch.subject_kind == "agent") & (AgentWatch.subject == sender),
        )))]

    def record_fire(self, watches):
        for watch in watches:
            row = _watch_row(watch.id)
            row.fires = watch.fires
            row.last_fired_at = watch.last_fired_at
            row.status = watch.status
        _scope.get().db.flush()

    def expired(self, now, limit):
        return [row.id for row in _remember(select(AgentWatch).where(
            AgentWatch.status == "active", AgentWatch.expires_at <= now,
        ).limit(limit))]

    def set_status(self, watch_id, status):
        _watch_row(watch_id).status = status
        _scope.get().db.flush()

    @contextmanager
    def begin(self):
        db = _scope.get().db
        # The reads that selected this write may already have opened its transaction.
        if not db.in_transaction():
            db.begin()
        try:
            yield
        except Exception:
            db.rollback()
            raise

    @contextmanager
    def expiry(self):
        scope = _scope.get()
        if not scope.protect_timer_writes:
            yield
            return
        db = scope.db
        scope.expiry_savepoint = db.begin_nested()
        # The SAVEPOINT starts after the timer flush. Keep those commit hints
        # and callbacks if the nested Watch flush adds effects and then fails.
        scope.carried_effects = _carried_effects(db)
        try:
            yield
        except Exception:
            if scope.expiry_savepoint is not None:
                try:
                    if not db.is_active:
                        # Preserve the failed-transaction exception the tick
                        # would get at commit, even though we can save its timers.
                        db.connection()
                finally:
                    self.rollback()
            raise

    def commit(self):
        scope = _scope.get()
        if scope.expiry_savepoint is not None:
            scope.expiry_savepoint.commit()
            scope.expiry_savepoint = None
        scope.db.commit()
        scope.protect_timer_writes = False
        scope.carried_effects.clear()

    def rollback(self):
        scope = _scope.get()
        if scope.expiry_savepoint is None:
            scope.db.rollback()
            return
        scope.expiry_savepoint.rollback()
        scope.expiry_savepoint = None
        for key, carried in scope.carried_effects.items():
            if carried is None:
                scope.db.info.pop(key, None)
            else:
                scope.db.info[key] = carried


def _room(db, workspace, name):
    return db.execute(select(Channel).where(
        Channel.workspace_id == workspace, Channel.name == name,
    )).scalar_one_or_none()


@dataclass(frozen=True)
class PostgresRelaySource:
    db: Session
    workspace: str
    room: Channel

    def readable_by(self, email):
        viewer = Principal("human", email=email, workspace_id=self.workspace)
        return can_view_channel(self.db, self.workspace, viewer, self.room)


class PostgresWatchAccess:
    def room(self, workspace, name, *, anonymous=False):
        scope = _scope.get()
        room = _room(scope.db, workspace, name)
        if room is None:
            return RoomRead(False)
        viewer = Principal("human", workspace_id=workspace) if anonymous else scope.viewer
        return RoomRead(True, can_view_channel(scope.db, workspace, viewer, room))

    def relay_source(self, workspace, name):
        db = _scope.get().db
        room = _room(db, workspace, name)
        return PostgresRelaySource(db, workspace, room) if room is not None else None

    def agent(self, workspace, name):
        scope = _scope.get()
        member = scope.db.get(WorkspaceMember, (workspace, name))
        return AgentUse(member is not None, member is not None and can_use_agent(scope.db, workspace, scope.viewer, member))

    def readers(self, workspace, name):
        db = _scope.get().db
        room = _room(db, workspace, name)
        people = frozenset(channel_participant_emails(db, room))
        owner = room.owner_email.strip().lower() if room.owner_email else None
        return OriginReaders(people, owner, not people and owner is None and is_personal_channel(db, room))

    def acting_person(self, workspace, name):
        db = _scope.get().db
        room = _room(db, workspace, name)
        if room is not None and is_personal_channel(db, room):
            return room.owner_email.strip().lower()
        return None

    def event_write_allowed(self, workspace):
        scope = _scope.get()
        row = scope.workspaces[workspace]
        return PostgresSharedEventAccess(scope.db).event_write_allowed(row)


class PostgresWatchSubjects:
    def exists(self, workspace, subject):
        db = _scope.get().db
        if subject.kind == "thread":
            return db.execute(select(Channel.id).where(
                Channel.workspace_id == workspace, Channel.name == subject.name,
            )).scalar_one_or_none() is not None
        return db.execute(select(WorkspaceMember.agent_name).where(
            WorkspaceMember.workspace_id == workspace, WorkspaceMember.agent_name == subject.name,
        )).scalar_one_or_none() is not None

    def workspace_state(self, workspace):
        scope = _scope.get()
        row = scope.db.get(Workspace, workspace)
        if row is None:
            return "missing"
        scope.workspaces[workspace] = row
        return "deleted" if row.status == "deleted" else "available"

    def sender_is_guest(self, workspace, sender):
        return is_guest_agent(_scope.get().db.get(WorkspaceMember, (workspace, sender)))

    def task(self, workspace, room):
        task = _scope.get().db.execute(select(KanbanTask).where(
            KanbanTask.workspace_id == workspace, KanbanTask.channel_name == room,
        )).scalar_one_or_none()
        return SubjectTask(task.title, task.status) if task is not None else None

    def title(self, workspace, room):
        row = _room(_scope.get().db, workspace, room)
        return row.title if row is not None else None


class PostgresWatchMessages:
    def __init__(self, rooms: RoomMessageStaging, open_room_scope, schedule):
        self.rooms = rooms
        self.open_room_scope = open_room_scope
        self.schedule = schedule

    async def stage(self, wake: Wake) -> SavedWake:
        scope = _scope.get()
        workspace = scope.workspaces[wake.workspace]
        token = workspace.password_hash
        metadata = {"target_agents": [wake.watcher], "watch": wake.watch, "cloud_agent_depth": wake.depth}
        if wake.acting_for is not None:
            metadata[ACTING_FOR] = wake.acting_for
        event = Event(type="workspace.message.posted", source=WATCH_SOURCE, target=f"channel/{wake.origin}",
                      payload={"content": wake.content, "message_type": "chat"}, metadata=metadata,
                      visibility="channel", network=wake.workspace)
        message = RoomPostMessage(event.id, event.network, event.type, event.source, RoomAddress(event.target),
                                  event.timestamp, event.payload, event.metadata, event.visibility)
        try:
            with self.open_room_scope(scope.db, event.network, parent_owns_commit=True, schedule=self.schedule,
                                      token=token, bearer=None, collect_notices=False):
                posted = (await self.rooms.stage_message(message)).message
        except EventRejected as exc:
            raise WakeRefused(exc.reason) from exc
        return SavedWake(event.id, event.type, event.source, event.target,
                         cast(dict, posted.payload), cast(dict, posted.metadata), posted.timestamp)
