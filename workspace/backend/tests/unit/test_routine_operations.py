from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.business.routine_schedule import (
    DailySchedule, IntervalSchedule, RoutineScheduleInput, StoredSchedule, compute_next_fires_at,
)
from app.business.routines import (
    CancelRoutine, CreateRoutine, EditRoutine, PersonalRoutineAgent, QueueRoutine, Routine, RoutineCaller,
    RoutineFire, RoutineOperations, RoutineRejected, RoutineReply, SourceRoom,
)


@pytest.mark.parametrize("schedule, stored", [
    (None, None),
    (None, StoredSchedule(None, None, None, 20)),
    (IntervalSchedule(15), StoredSchedule(None, None, None, 20)),
    (DailySchedule(9, 0), StoredSchedule(9, 30, None, None)),
])
def test_routine_refuses_inconsistent_schedule_facts(schedule, stored):
    with pytest.raises(ValueError, match="schedule"):
        Routine("r", "ws", "Daily", "Task", None, schedule, "one", "queue",
                datetime.now(timezone.utc), stored_schedule=stored)


@pytest.mark.parametrize("schedule, stored", [
    (None, StoredSchedule(9, None, None, None)),
    (IntervalSchedule(15), StoredSchedule(None, 30, None, 15)),
])
def test_routine_keeps_incomplete_or_stray_stored_fields(schedule, stored):
    routine = Routine("r", "ws", "Daily", "Task", None, schedule, "one", "queue",
                      datetime.now(timezone.utc), stored_schedule=stored)
    assert routine.schedule == schedule
    assert routine.schedule_fields == stored


class MemoryRoutinePorts:
    def __init__(self):
        self.rows = {}
        self.queues = {}
        self.members = {}
        self.fires = {}
        self.events = []
        self.reject_save = False
        self.agents = {"one", "two", "yumi"}
        self.source_rooms = {"origin": SourceRoom("origin", "active"), "gone": SourceRoom("gone", "deleted")}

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
        return self.rows.get(routine_id)

    def for_cancel(self, routine_id):
        return self.rows.get(routine_id)

    def lock_for_run(self, routine_id):
        self.events.append("run lock")
        return self.rows.get(routine_id)

    def save(self, routine, *, previous=None, supplied=()):
        assert self.writing
        self.events.append("save")
        if self.reject_save and routine.created_by == "two":
            raise RuntimeError("routine storage refused the write")
        self.staged[routine.id] = routine

    def list(self, status, channel):
        return list(self.rows.values())

    def for_source_room(self, channel):
        return [row for row in self.rows.values() if row.source_channel_name == channel]

    def runs(self, routine, limit):
        return self.fires.get(routine.id, [])[:limit]

    def agent(self, name):
        return name in self.agents

    def personal_agent(self, name):
        return name == "yumi"

    def source_room(self, name):
        return self.source_rooms.get(name)

    def room(self, name):
        return self.queues.get(name)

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


@pytest.fixture
def routines():
    ports = MemoryRoutinePorts()
    return RoutineOperations(ports, ports, ports, ports, ports), ports


CALLER = RoutineCaller("ws", True)


def test_calendar_uses_the_next_utc_occurrence_and_wakes_at_an_interval():
    monday = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
    assert compute_next_fires_at(9, 0, [0], now=monday) == monday + timedelta(days=7)
    assert compute_next_fires_at(9, 0, [1, 4], now=monday) == monday + timedelta(days=1)
    assert compute_next_fires_at(None, None, None, 11, now=monday) == monday + timedelta(minutes=11)


@pytest.mark.asyncio
@pytest.mark.parametrize(("caller", "schedule", "source", "room", "status", "message"), [
    (RoutineCaller(None, False), RoutineScheduleInput(), "unknown", "gone", 404, "Network not found"),
    (RoutineCaller("ws", False), RoutineScheduleInput(), "unknown", "gone", 401, "Invalid credentials"),
    (CALLER, RoutineScheduleInput(interval_minutes=0), "unknown", "gone", 400, "interval_minutes must be 1-1440"),
    (CALLER, RoutineScheduleInput(interval_minutes=10), "unknown", "gone", 403, "is not a member"),
    (CALLER, RoutineScheduleInput(interval_minutes=10), "one", "gone", 400, "Source conversation not found"),
])
async def test_agreement_refuses_in_wire_order_without_writing(routines, caller, schedule, source, room, status, message):
    operations, ports = routines
    with pytest.raises(RoutineRejected, match=message) as refusal:
        await operations.agree_routine(caller, CreateRoutine("Name", "Task", source, schedule, source_channel=room))
    assert refusal.value.status == status
    assert ports.rows == ports.queues == ports.members == {}


@pytest.mark.asyncio
async def test_a_personal_agent_cannot_have_a_queue(routines):
    operations, ports = routines
    with pytest.raises(PersonalRoutineAgent):
        await operations.agree_routine(CALLER, CreateRoutine("Name", "Task", "yumi", RoutineScheduleInput(interval_minutes=10)))
    assert ports.events == ["open", ("prepare", "Name", "Task", "Every 10 minutes", None), "rollback"]
    assert ports.rows == ports.queues == ports.members == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["new_queue", "existing_queue", "rejected"])
async def test_edit_prepares_and_stages_the_agreement_with_its_room_atomically(routines, case):
    operations, ports = routines
    original = await operations.agree_routine(CALLER, CreateRoutine("Name", "Task", "one", RoutineScheduleInput(interval_minutes=10)))
    assert original.schedule == IntervalSchedule(10)
    if case == "existing_queue":
        await operations.agree_routine(CALLER, CreateRoutine("Other", "Task", "two", RoutineScheduleInput(interval_minutes=10)))
    ports.events.clear()
    ports.reject_save = case == "rejected"
    edit = EditRoutine(original.id, RoutineScheduleInput(interval_minutes=120), message=" New task ",
                       source="openagents:two", source_channel="origin", conversation_history="notes")
    prepared = ("prepare", "Name", "New task", "Every 2h", "notes")
    if case == "rejected":
        with pytest.raises(RuntimeError, match="storage refused"):
            await operations.agree_routine(CALLER, edit)
        assert ports.events == ["open", "save", "queue", "membership", prepared, "save", "rollback"]
        assert ports.rows[original.id] == original
        assert set(ports.queues) == {"routines:one"}
        assert ports.members == {"routines:one": "one"}
    else:
        edited = await operations.agree_routine(CALLER, edit)
        expected = ["open", "save", "queue", "membership", prepared, "save", "commit"]
        assert ports.events == (expected if case == "new_queue" else ["open", prepared, "save", "commit"])
        assert edited.id == original.id and edited.source_channel_name == "origin"
        assert edited.context == "Instructions for New task"
        assert edited.next_fires_at > original.next_fires_at
        assert edited.channel_name == "routines:two" and edited.created_by == "two"
        assert ports.members == {"routines:one": "one", "routines:two": "two"}
        queue = ports.queues["routines:two"]
        assert (queue.title, queue.master_agent, queue.created_by, queue.visibility) == ("two", "two", "system:routine", "public")


@pytest.mark.asyncio
async def test_noop_schedule_and_written_context_survive_edits_and_run_now_only_stamps_the_due_time(routines):
    operations, ports = routines
    created = await operations.agree_routine(CALLER, CreateRoutine("Name", "Task", "one", RoutineScheduleInput(9, 15), context="Written"))
    ports.events.clear()
    edited = await operations.agree_routine(CALLER, EditRoutine(created.id, RoutineScheduleInput(days=list(range(7))), name="Renamed"))
    assert (edited.schedule.days, edited.next_fires_at, edited.context) == (None, created.next_fires_at, "Written")
    assert ports.events == ["open", "save", "commit"]
    ports.events.clear()
    before = datetime.now(timezone.utc)
    operations.control_routine(CALLER, QueueRoutine(created.id))
    assert before <= ports.rows[created.id].next_fires_at <= datetime.now(timezone.utc)
    assert ports.events == ["open", "run lock", "save", "commit"]
    cancellation = CancelRoutine(operations.routine_for_cancel(created.id))
    assert cancellation.routine.workspace == CALLER.workspace
    with pytest.raises(RoutineRejected, match="Routine not found") as refused:
        operations.control_routine(RoutineCaller("other", True), cancellation)
    assert refused.value.status == 404 and ports.rows[created.id].status == "active"
    operations.control_routine(CALLER, cancellation)
    assert ports.rows[created.id].status == "cancelled" and "routines:one" in ports.queues


def test_readback_distinguishes_run_outcomes_and_limits_shared_fields(routines):
    operations, ports = routines
    now = datetime.now(timezone.utc)
    timestamp = int(now.timestamp() * 1000)
    routine = Routine("r", "ws", "Daily", "Secret task", "Secret instructions", DailySchedule(9, 0),
                      "one", "routines:one", now, "origin")
    ports.rows[routine.id] = routine
    ports.fires[routine.id] = [
        RoutineFire("working", timestamp, "routines:one", None, []),
        RoutineFire("old", timestamp, "routines:two", timestamp + 1, []),
        RoutineFire("failed", timestamp, "routines:two", None, [RoutineReply("chat", "failed", "broken")]),
        RoutineFire("ok", timestamp, "routines:one", None, [RoutineReply("chat", "", "x" * 2001)]),
    ]
    runs = operations.list_runs(CALLER, routine.id, 20)
    assert [run.status for run in runs] == ["waiting", "unanswered", "failed", "responded"]
    assert (runs[2].channel_name, runs[2].summary, runs[3].summary) == ("routines:two", "broken", "x" * 2000)
    entry, = operations.list_routines(CALLER, None, None)
    assert entry.latest_run == runs[0] and entry.routine.context == "Secret instructions"
    summary, = operations.source_room_summary("origin")
    assert set(asdict(summary)) == {"id", "name", "status", "schedule", "timezone", "next_fires_at", "last_fired_at"}
