"""Memory ports for routines tests."""

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

from tests.unit.shared_facts import room_value, agent_value


class MemoryRoutinePorts:
    def __init__(self, workspace="ws", clock=None):
        self.workspace = workspace
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.rows = {}
        self.queues = {}
        self.members = {}
        self.fires = {}
        self.events = []
        self.supplied_fields = []
        self.reject_save = False
        self.agents = {"one", "two", "yumi"}
        self.source_rooms = {"origin": room_value("origin"), "gone": room_value("gone", status="deleted")}

    def open(self):
        self.staged = {}
        self.new_queues = {}
        self.new_members = {}
        self.writing = False
        self.events.append("open")

    def write(self):
        self.writing = True

    def commit(self):
        assert self.writing
        self.rows.update(self.staged)
        self.queues.update(self.new_queues)
        self.members.update(self.new_members)
        self.events.append("commit")

    def rollback(self):
        self.staged.clear()
        self.new_queues.clear()
        self.new_members.clear()
        self.events.append("rollback")

    def get(self, routine_id):
        row = self.rows.get(routine_id)
        return row if row is not None and row.workspace == self.workspace else None

    def for_cancel(self, routine_id):
        return self.rows.get(routine_id)

    def lock_for_run(self, routine_id):
        self.events.append("run lock")
        return self.get(routine_id)

    def save(self, routine, *, previous=None, supplied=()):
        assert self.writing
        assert routine.workspace == self.workspace
        self.events.append("save")
        self.supplied_fields.append(supplied)
        if self.reject_save and routine.created_by == "two":
            raise RuntimeError("routine storage refused the write")
        saved = self.get(routine.id)
        created_at = saved.created_at if saved is not None else self.clock()
        self.staged[routine.id] = replace(routine, created_at=created_at)

    def list(self, status, channel):
        def matches(row):
            return (row.workspace == self.workspace
                    and (row.status == status if status else row.status != "cancelled")
                    and (not channel or channel in (row.channel_name, row.source_channel_name)))
        return sorted(filter(matches, self.rows.values()), key=lambda row: row.next_fires_at)

    def for_source_room(self, channel):
        rows = (row for row in self.rows.values() if row.workspace == self.workspace
                and row.source_channel_name == channel and row.status != "cancelled")
        return sorted(rows, key=lambda row: (row.created_at is None, row.created_at))

    def runs(self, routine, limit):
        fires = self.fires.get((routine.workspace, routine.id), ())
        return sorted(fires, key=lambda fire: (fire.timestamp, fire.id), reverse=True)[:limit]

    def agent(self, name, *, lock=False):
        """The shared Agents answer: any member by name; "yumi" is the built-in assistant."""
        return agent_value(name, builtin_assistant=name == "yumi") if name in self.agents else None

    def room(self, name, *, lock=False):
        """The shared Rooms answer, any status: a routine queue or another room."""
        return self.source_rooms.get(name) or self.queues.get(name)

    def create(self, draft):
        assert self.writing
        self.events.append("queue")
        self.new_queues[draft.name] = draft
        return SimpleNamespace(id=draft.name)

    def add_agent(self, room, agent):
        assert self.writing
        self.events.append("membership")
        self.new_members[room] = agent

    async def prepare(self, name, message, schedule, history):
        self.events.append(("prepare", name, message, schedule, history))
        return f"Instructions for {message}"
