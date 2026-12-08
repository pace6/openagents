"""Memory ports for watches tests."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

from app.business.watches import AgentUse, OriginReaders, RoomRead, SavedWake, WatchRecord, WatchSubject


class MemoryRelaySource:
    def __init__(self, ports, name):
        self.ports = ports
        self.name = name

    def readable_by(self, email):
        return self.ports.room_read(self.name, reader=email, anonymous=email is None).readable


class MemoryWatchPorts:
    def __init__(self, workspace="ws", clock=None):
        self.workspace = workspace
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.rows = {}
        self.persisted = {}
        self.rooms = {
            "origin": RoomRead(True, True),
            "work": RoomRead(True, True),
            "other": RoomRead(True, True),
        }
        self.views = {}
        self.source_reads = []
        self.audience = {}
        self.agents = {"agent-alpha": AgentUse(True, True)}
        self.guest = False
        self.workspace_status = "available"
        self.guard = True
        self.tasks = {}
        self.titles = {}
        self.errors = {}
        self.pending = []
        self.messages = []
        self.steps = []

    def get(self, watch_id):
        return self.rows.get(watch_id)

    def active_for(self, workspace, watcher):
        return [row.id for row in self.list_active(workspace, watcher, None)]

    def find_active(self, entry):
        return next((row for row in self.list_active(entry.workspace, entry.watcher, None)
                     if row.enrollment.origin == entry.origin and row.enrollment.subject == entry.subject), None)

    def list_active(self, workspace, watcher, origin):
        return sorted(
            (row for row in self.rows.values() if row.status == "active" and row.enrollment.workspace == workspace
             and (watcher is None or row.enrollment.watcher == watcher)
             and (origin is None or row.enrollment.origin == origin)),
            key=lambda row: row.enrollment.expires_at,
        )

    def save(self, enrollment, fires, watch_id=None):
        if watch_id is None:
            watch_id = str(uuid4())
            self.rows[watch_id] = WatchRecord(watch_id, enrollment, fires, "active", created_at=self.clock())
        else:
            row = self.rows[watch_id]
            refreshed = replace(row.enrollment, note=enrollment.note, max_fires=enrollment.max_fires,
                                expires_at=enrollment.expires_at)
            self.rows[watch_id] = replace(row, enrollment=refreshed, fires=fires)
        self.steps.append("save")
        return watch_id

    def matching(self, workspace, origin, sender):
        return [row for row in self.rows.values() if row.status == "active"
                and row.enrollment.workspace == workspace
                and row.enrollment.subject in (WatchSubject("thread", origin), WatchSubject("agent", sender))]

    def record_fire(self, watches):
        self.steps.append("counts")
        self.rows.update((watch.id, watch) for watch in watches)

    def expired(self, now, limit):
        return [watch.id for watch in self.rows.values()
                if watch.status == "active" and watch.enrollment.expires_at <= now][:limit]

    def set_status(self, watch_id, status):
        self.rows[watch_id] = replace(self.rows[watch_id], status=status)
        self.steps.append(status)

    @contextmanager
    def begin(self):
        self.steps.append("begin")
        try:
            yield
        except Exception:
            self.rollback()
            raise

    @contextmanager
    def expiry(self):
        yield

    def commit(self):
        self.persisted = dict(self.rows)
        self.messages.extend(self.pending)
        self.pending.clear()
        self.steps.append("commit")

    def rollback(self):
        self.rows = dict(self.persisted)
        self.pending.clear()
        self.steps.append("rollback")

    def room_read(self, name, *, reader=None, anonymous=False):
        return self.views.get((name, reader, anonymous), self.rooms.get(name, RoomRead(False)))

    def room(self, workspace, name, *, anonymous=False):
        return self.room_read(name, anonymous=anonymous) if workspace == self.workspace else RoomRead(False)

    def relay_source(self, workspace, name):
        self.source_reads.append(name)
        return MemoryRelaySource(self, name) if self.room(workspace, name).exists else None

    def agent(self, workspace, name):
        return self.agents.get(name, AgentUse(False)) if workspace == self.workspace else AgentUse(False)

    def readers(self, workspace, name):
        if workspace == self.workspace and name in self.audience:
            return self.audience[name]
        return OriginReaders(frozenset(), None, False)

    def acting_person(self, workspace, name):
        audience = self.readers(workspace, name)
        return audience.owner if audience.personal else None

    def event_write_allowed(self, workspace):
        return self.guard

    def exists(self, workspace, subject):
        return (self.room(workspace, subject.name).exists if subject.kind == "thread"
                else self.agent(workspace, subject.name).exists)

    def workspace_state(self, workspace):
        return self.workspace_status if workspace == self.workspace else "missing"

    def sender_is_guest(self, workspace, sender):
        return self.guest

    def task(self, workspace, room):
        return self.tasks.get(room)

    def title(self, workspace, room):
        return self.titles.get(room, room) if workspace == self.workspace else None

    async def stage(self, wake):
        self.steps.append("stage")
        if wake.origin in self.errors:
            raise self.errors[wake.origin]
        self.pending.append(wake)
        return SavedWake(str(len(self.messages) + 1), "workspace.message.posted", "system:watch",
                         f"channel/{wake.origin}", {"content": wake.content}, wake.watch, 1)

    def publish(self, workspace, wake):
        assert self.messages[-1].origin == wake.target.removeprefix("channel/")
        self.steps.append("publish")

    async def dispatch(self, workspace, wake, *, wait):
        self.steps.append("await hosted" if wait else "schedule hosted")
        if "hosted" in self.errors:
            raise self.errors["hosted"]
