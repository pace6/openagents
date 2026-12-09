from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone

import pytest

from app.business.routine_schedule import (
    DailySchedule, IntervalSchedule, RoutineScheduleInput, StoredSchedule, compute_next_fires_at,
)
from app.business.routines import (
    CancelRoutine, CreateRoutine, EditRoutine, PersonalRoutineAgent, QueueRoutine, Routine, RoutineCaller,
    RoutineFire, RoutineOperations, RoutinePort, RoutineRejected, RoutineReply, fallback_context,
)
from tests.fakes.routines import MemoryRoutinePorts
from tests.unit.shared_facts import room_value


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


@pytest.fixture
def routines():
    ports = MemoryRoutinePorts()
    return RoutineOperations(ports, ports, ports, ports, ports), ports


CALLER = RoutineCaller("ws", True)


def test_calendar_uses_the_next_utc_occurrence_and_wakes_at_an_interval():
    monday = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
    assert compute_next_fires_at(9, 0, [0], now=monday) == monday + timedelta(days=7)
    assert compute_next_fires_at(9, 0, [1, 4], now=monday) == monday + timedelta(days=1)
    for interval in (5, 11):
        assert compute_next_fires_at(None, None, None, interval, now=monday) == monday + timedelta(minutes=interval)
    assert compute_next_fires_at(10, 0, None, now=monday) == monday + timedelta(hours=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(("caller", "schedule", "source", "room", "status", "message"), [
    (RoutineCaller(None, False), RoutineScheduleInput(), "unknown", "gone", 404, "Network not found"),
    (RoutineCaller("ws", False), RoutineScheduleInput(), "unknown", "gone", 401, "Invalid credentials"),
    (CALLER, RoutineScheduleInput(interval_minutes=0), "unknown", "gone", 400, "interval_minutes must be 1-1440"),
    (CALLER, RoutineScheduleInput(interval_minutes=1441), "unknown", "gone", 400, "interval_minutes must be 1-1440"),
    (CALLER, RoutineScheduleInput(8, 0, interval_minutes=15), "unknown", "gone", 400, "not both"),
    (CALLER, RoutineScheduleInput(hour=9, interval_minutes=60), "missing", None, 400, "not both"),
    (CALLER, RoutineScheduleInput(), "unknown", "gone", 400, "Specify either interval_minutes"),
    (CALLER, RoutineScheduleInput(interval_minutes=15, days=[0, 1]), "unknown", "gone", 400,
     "days is not allowed in interval mode"),
    (CALLER, RoutineScheduleInput(hour=9), "unknown", "gone", 400, "hour and minute are both required"),
    (CALLER, RoutineScheduleInput(interval_minutes=10), "unknown", "gone", 403, "is not a member"),
    (CALLER, RoutineScheduleInput(interval_minutes=15), "openagents:not-a-real-agent", None, 403, "is not a member"),
    (CALLER, RoutineScheduleInput(interval_minutes=60), "missing", None, 403, "is not a member"),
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
@pytest.mark.parametrize("source", ["missing-thread", "other-private-thread", "routines:one", "routine:legacy", "gone"])
async def test_legacy_hint_is_ignored_but_an_explicit_bad_source_is_rejected(routines, source):
    operations, ports = routines
    ports.source_rooms["routines:one"] = room_value("routines:one")
    ports.source_rooms["routine:legacy"] = room_value("routine:legacy")
    request = CreateRoutine("Name", "Task", "one", RoutineScheduleInput(interval_minutes=60))
    unlinked = await operations.agree_routine(CALLER, replace(request, channel=source))
    assert unlinked.source_channel_name is None
    for invalid in (replace(request, source_channel=source), EditRoutine(unlinked.id, RoutineScheduleInput(),
                                                                        source_channel=source)):
        with pytest.raises(RoutineRejected, match="Source conversation not found") as refusal:
            await operations.agree_routine(CALLER, invalid)
        assert refusal.value.status == 400
    assert ports.rows == {unlinked.id: unlinked}


@pytest.mark.asyncio
async def test_link_edit_preserves_the_schedule_and_queue_but_rejects_an_empty_explicit_source(routines):
    operations, ports = routines
    row = await operations.agree_routine(
        CALLER, CreateRoutine("Name", "Task", "one", RoutineScheduleInput(interval_minutes=60), channel="old-hint"),
    )
    linked = await operations.agree_routine(
        CALLER, EditRoutine(row.id, RoutineScheduleInput(), source_channel="origin", context="Author's instructions"),
    )
    assert linked == replace(row, source_channel_name="origin", context="Author's instructions")
    with pytest.raises(RoutineRejected, match="Source conversation not found") as refusal:
        await operations.agree_routine(CALLER, EditRoutine(row.id, RoutineScheduleInput(), source_channel=""))
    assert refusal.value.status == 400
    assert ports.rows[row.id] == linked


@pytest.mark.asyncio
@pytest.mark.parametrize(("before", "edit", "expected", "name"), [
    (RoutineScheduleInput(8, 30), RoutineScheduleInput(hour=10), DailySchedule(10, 30), "Renamed"),
    (RoutineScheduleInput(8, 30, [0, 1, 2]), RoutineScheduleInput(days=[5, 6]), DailySchedule(8, 30, [5, 6]), None),
    (RoutineScheduleInput(8, 30, [0, 1]), RoutineScheduleInput(interval_minutes=30), IntervalSchedule(30), None),
    (RoutineScheduleInput(interval_minutes=30), RoutineScheduleInput(9, 15), DailySchedule(9, 15), None),
    (RoutineScheduleInput(interval_minutes=1440), RoutineScheduleInput(interval_minutes=1), IntervalSchedule(1), None),
])
async def test_edit_revises_the_schedule_without_replacing_the_routine(routines, before, edit, expected, name):
    operations, ports = routines
    row = await operations.agree_routine(CALLER, CreateRoutine("Name", "Task", "one", before, context="Keep"))
    row = replace(row, last_fired_at=row.created_at - timedelta(minutes=10))
    ports.rows[row.id] = row
    start = datetime.now(timezone.utc)
    updated = await operations.agree_routine(CALLER, EditRoutine(row.id, edit, name=name))
    finish = datetime.now(timezone.utc)
    assert updated.schedule_fields == expected
    assert (updated.id, updated.last_fired_at, updated.created_at, updated.name, updated.message, updated.context) == (
        row.id, row.last_fired_at, row.created_at, name or row.name, "Task", "Keep",
    )
    assert compute_next_fires_at(expected.hour, expected.minute, expected.days, expected.interval_minutes,
                                 now=start) <= updated.next_fires_at <= compute_next_fires_at(
        expected.hour, expected.minute, expected.days, expected.interval_minutes, now=finish,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("fields", "status", "message"), [
    ({"schedule": RoutineScheduleInput(hour=9)}, 400, "hour and minute are both required"),
    ({"schedule": RoutineScheduleInput(8, 0, interval_minutes=15)}, 400, "not both"),
    ({"schedule": RoutineScheduleInput(interval_minutes=0)}, 400, "interval_minutes must be 1-1440"),
    ({"schedule": RoutineScheduleInput(interval_minutes=1441)}, 400, "interval_minutes must be 1-1440"),
    ({"source": "openagents:nope"}, 403, "is not a member"),
    ({"status": "cancelled"}, 400, "status must be 'active' or 'paused'"),
])
async def test_edit_refuses_invalid_changes_without_replacing_the_agreement(routines, fields, status, message):
    operations, ports = routines
    row = await operations.agree_routine(CALLER, CreateRoutine("Name", "Task", "one",
                                                               RoutineScheduleInput(interval_minutes=30)))
    edit = replace(EditRoutine(row.id, RoutineScheduleInput()), **fields)
    with pytest.raises(RoutineRejected, match=message) as refusal:
        await operations.agree_routine(CALLER, edit)
    assert refusal.value.status == status
    assert ports.rows == {row.id: row}


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule", [RoutineScheduleInput(8, 30, [0, 1]), RoutineScheduleInput(interval_minutes=30)])
async def test_pause_resume_and_cancel_keep_the_agreement_and_rearm_only_on_resume(routines, schedule):
    operations, ports = routines
    row = await operations.agree_routine(CALLER, CreateRoutine("Name", "Task", "one",
                                                               schedule, context="Keep"))
    row = replace(row, next_fires_at=row.created_at - timedelta(minutes=10))
    ports.rows[row.id] = row
    edit = EditRoutine(row.id, RoutineScheduleInput())
    paused = await operations.agree_routine(CALLER, replace(edit, status="paused"))
    assert paused == replace(row, status="paused")
    assert [x.routine for x in operations.list_routines(CALLER, None, None)] == [paused]
    with pytest.raises(RoutineRejected, match="Resume the routine before running it"):
        operations.control_routine(CALLER, QueueRoutine(row.id))
    resumed = await operations.agree_routine(CALLER, replace(edit, status="active"))
    assert resumed.status == "active" and resumed.next_fires_at > paused.next_fires_at
    await operations.agree_routine(CALLER, replace(edit, status="paused"))
    operations.control_routine(CALLER, CancelRoutine(operations.routine_for_cancel(row.id)))
    assert ports.rows[row.id].status == "cancelled"
    assert operations.list_routines(CALLER, None, None) == []
    with pytest.raises(RoutineRejected, match="Routine is cancelled") as refusal:
        await operations.agree_routine(CALLER, replace(edit, name="Back from the dead"))
    assert refusal.value.status == 400


@pytest.mark.asyncio
async def test_edit_keeps_noop_interval_and_refreshes_the_fallback_or_explicit_context(routines):
    operations, ports = routines
    interval = RoutineScheduleInput(interval_minutes=60)
    hourly = await operations.agree_routine(CALLER, CreateRoutine("Hourly", "Task", "one", interval))
    same_interval = await operations.agree_routine(CALLER, EditRoutine(hourly.id, interval, name="Renamed"))
    assert (same_interval.name, same_interval.next_fires_at) == ("Renamed", hourly.next_fires_at)

    schedule = RoutineScheduleInput(interval_minutes=30)
    row = await operations.agree_routine(
        CALLER, CreateRoutine("Old", "Task", "one", schedule, context=fallback_context("Old", "Task", "Every 30 minutes")),
    )
    rename = EditRoutine(row.id, RoutineScheduleInput(), name="New")
    matched = await operations.agree_routine(CALLER, rename)
    assert matched.next_fires_at == row.next_fires_at
    assert matched.context == "Routine: New\n\nTask: Task\nSchedule: Every 30 minutes"
    rescheduled = await operations.agree_routine(CALLER, EditRoutine(row.id, RoutineScheduleInput(interval_minutes=120)))
    assert rescheduled.context == "Routine: New\n\nTask: Task\nSchedule: Every 2h"
    created = await operations.agree_routine(CALLER, CreateRoutine("Name", "Task", "one", schedule))
    task_edit = EditRoutine(created.id, RoutineScheduleInput(), message="New task")
    regenerated = await operations.agree_routine(CALLER, task_edit)
    assert regenerated.context == "Instructions for New task"
    explicit = await operations.agree_routine(CALLER, replace(task_edit, routine_id=row.id, context="Written"))
    assert explicit.context == "Written"
    ports.events.clear()
    written = await operations.agree_routine(CALLER, CreateRoutine("Written routine", "Task", "one", schedule, context="Written"))
    authored = await operations.agree_routine(CALLER, EditRoutine(written.id, RoutineScheduleInput(interval_minutes=120),
                                                                  name="Renamed"))
    assert (authored.context, authored.schedule) == ("Written", IntervalSchedule(120))
    assert not any(isinstance(step, tuple) and step[0] == "prepare" for step in ports.events)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["new_queue", "existing_queue", "rejected", "agent_only"])
async def test_edit_prepares_and_stages_the_agreement_with_its_room_atomically(routines, case):
    operations, ports = routines
    interval = 30 if case == "agent_only" else 10
    original = await operations.agree_routine(
        CALLER, CreateRoutine("Name", "Task", "one", RoutineScheduleInput(interval_minutes=interval)),
    )
    assert original.schedule == IntervalSchedule(interval)
    assert original.channel_name == "routines:one"
    if case == "agent_only":
        edited = await operations.agree_routine(CALLER, EditRoutine(original.id, RoutineScheduleInput(),
                                                                     source="openagents:two"))
        assert (edited.id, edited.created_by, edited.channel_name, edited.schedule) == (
            original.id, "two", "routines:two", original.schedule,
        )
        return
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
    for initial, resent in (
        (RoutineScheduleInput(9, 15), RoutineScheduleInput(days=list(range(7)))),
        (RoutineScheduleInput(8, 30), RoutineScheduleInput(8, 30, list(range(7)))),
    ):
        created = await operations.agree_routine(CALLER, CreateRoutine("Name", "Task", "one", initial, context="Written"))
        ports.events.clear()
        edited = await operations.agree_routine(CALLER, EditRoutine(created.id, resent, name="Renamed"))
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


def test_readback_distinguishes_run_outcomes(routines):
    operations, ports = routines
    now = datetime.now(timezone.utc)
    timestamp = int(now.timestamp() * 1000)
    routine = Routine("r", "ws", "Daily", "Secret task", "Secret instructions", DailySchedule(9, 0),
                      "one", "routines:one", now, "origin")
    ports.rows[routine.id] = routine
    ports.fires[(routine.workspace, routine.id)] = [
        RoutineFire("working", timestamp, "routines:one", None, [RoutineReply("thinking", "", "Waiting for tool")]),
        RoutineFire("old", timestamp - 1, "routines:two", timestamp, []),
        RoutineFire("failed", timestamp - 2, "routines:two", None, [RoutineReply("error", "", "broken")]),
        RoutineFire("ok", timestamp - 3, "routines:one", None, [RoutineReply("chat", "", "x" * 2001)]),
        RoutineFire("failed-status", timestamp - 4, "routines:two", None, [RoutineReply("chat", "failed", "broken")]),
        RoutineFire("stale", timestamp - 31 * 60_000, "routines:one", None, []),
    ]
    runs = operations.list_runs(CALLER, routine.id, 20)
    assert [run.status for run in runs] == ["waiting", "unanswered", "failed", "responded", "failed", "unanswered"]
    assert (runs[2].channel_name, runs[2].summary, runs[3].summary) == ("routines:two", "broken", "x" * 2000)
    assert runs[0].summary is None
    other = replace(routine, id="other")
    ports.rows[other.id] = other
    ports.fires[(other.workspace, other.id)] = [
        RoutineFire("other-run", timestamp - 10, "routines:one", timestamp, [
            RoutineReply("chat", "", "Second result"),
        ]),
    ]
    entries = {entry.routine.id: entry for entry in operations.list_routines(CALLER, None, None)}
    assert entries[routine.id].latest_run == runs[0]
    assert entries[routine.id].routine.context == "Secret instructions"
    assert entries[other.id].latest_run.summary == "Second result"


def test_routine_port_projects_guest_summary_without_task_or_context(routines):
    operations, ports = routines
    now = datetime(2026, 12, 8, 3, 55, tzinfo=timezone.utc)
    routine = Routine("r", "ws", "Daily", "Secret task", "Secret instructions", DailySchedule(9, 0),
                      "one", "routines:one", now, "origin", last_fired_at=now - timedelta(days=1),
                      created_at=now - timedelta(days=2))
    ports.rows = {
        "r": routine,
        "other-room": replace(routine, id="other-room", source_channel_name="other"),
        "other-workspace": replace(routine, id="other-workspace", workspace="other"),
        "cancelled": replace(routine, id="cancelled", status="cancelled"),
    }
    port: RoutinePort = operations
    summary, = port.source_room_summary("origin")
    assert asdict(summary) == {
        "id": "r", "name": "Daily", "status": "active", "schedule": {"hour": 9, "minute": 0, "days": None},
        "timezone": "UTC", "next_fires_at": now, "last_fired_at": now - timedelta(days=1),
    }


def test_a_daily_time_is_on_the_routines_own_clock():
    # 23:30 UTC on Sunday is 06:30 on Monday in Bangkok.
    sunday_night = datetime(2026, 12, 6, 23, 30, tzinfo=timezone.utc)
    nine_bkk = compute_next_fires_at(9, 0, None, now=sunday_night, tz="Asia/Bangkok")
    assert nine_bkk == datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
    # Weekdays are Bangkok's: 06:00 Monday there is 23:00 Sunday in UTC.
    saturday = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
    assert compute_next_fires_at(6, 0, [0], now=saturday, tz="Asia/Bangkok") == datetime(2026, 12, 6, 23, tzinfo=timezone.utc)
    assert compute_next_fires_at(6, 0, [0], now=saturday) == datetime(2026, 12, 7, 6, tzinfo=timezone.utc)
    # An interval does not care about clocks.
    assert compute_next_fires_at(None, None, None, 30, now=saturday, tz="Asia/Bangkok") == saturday + timedelta(minutes=30)


@pytest.mark.asyncio
async def test_create_and_edit_keep_the_timezone_and_move_the_next_fire(routines):
    operations, ports = routines
    row = await operations.agree_routine(CALLER, CreateRoutine(
        "Name", "Task", "one", RoutineScheduleInput(9, 0), timezone="Asia/Bangkok"))
    assert row.timezone == "Asia/Bangkok"
    assert row.next_fires_at.astimezone(timezone(timedelta(hours=7))).hour == 9
    utc = await operations.agree_routine(CALLER, EditRoutine(row.id, RoutineScheduleInput(), timezone="UTC"))
    assert utc.timezone == "UTC" and utc.next_fires_at.hour == 9
    kept = await operations.agree_routine(CALLER, EditRoutine(row.id, RoutineScheduleInput(hour=10)))
    assert kept.timezone == "UTC" and kept.next_fires_at.hour == 10


@pytest.mark.asyncio
async def test_a_routine_without_a_timezone_is_utc_and_a_bad_one_is_refused(routines):
    operations, _ = routines
    row = await operations.agree_routine(CALLER, CreateRoutine("Name", "Task", "one", RoutineScheduleInput(9, 0)))
    assert row.timezone == "UTC" and row.next_fires_at.hour == 9
    with pytest.raises(RoutineRejected, match="IANA"):
        await operations.agree_routine(CALLER, CreateRoutine(
            "Name", "Task", "one", RoutineScheduleInput(9, 0), timezone="Bangkok"))



@pytest.mark.asyncio
async def test_two_interval_routines_share_the_agents_existing_queue(routines):
    operations, ports = routines
    request = CreateRoutine("Test routine", "ping", "openagents:one", RoutineScheduleInput(interval_minutes=5))
    first = await operations.agree_routine(CALLER, request)
    ports.events.clear()
    second = await operations.agree_routine(
        CALLER, replace(request, schedule=RoutineScheduleInput(interval_minutes=6)),
    )

    assert first.id != second.id
    assert first.channel_name == second.channel_name == "routines:one"
    assert "queue" not in ports.events



@pytest.mark.asyncio
async def test_routine_edit_returns_the_status_read_after_a_concurrent_cancel(routines, monkeypatch):
    operations, ports = routines
    created = await operations.agree_routine(
        CALLER, CreateRoutine("Queue check", "Old task", "one", RoutineScheduleInput(interval_minutes=60)),
    )
    commit = ports.commit

    def commit_with_concurrent_cancel():
        commit()
        ports.rows[created.id] = replace(ports.rows[created.id], status="cancelled")

    monkeypatch.setattr(ports, "commit", commit_with_concurrent_cancel)
    edited = await operations.agree_routine(
        CALLER, EditRoutine(created.id, RoutineScheduleInput(), message="New task", status="active"),
    )
    assert (edited.status, edited.message) == ("cancelled", "New task")


@pytest.mark.asyncio
async def test_mixed_routine_resumes_and_keeps_the_minute_until_its_interval_changes(routines):
    operations, ports = routines
    created = await operations.agree_routine(
        CALLER, CreateRoutine("Queue check", "New task", "one", RoutineScheduleInput(interval_minutes=15)),
    )
    mixed = StoredSchedule(None, 30, None, 15)
    ports.rows[created.id] = replace(created, stored_schedule=mixed)

    edit = EditRoutine(created.id, RoutineScheduleInput())
    paused = await operations.agree_routine(CALLER, replace(edit, status="paused"))
    assert paused.status == "paused"
    starting = datetime.now(timezone.utc)
    resumed = await operations.agree_routine(CALLER, replace(edit, status="active"))
    ended = datetime.now(timezone.utc)
    assert starting + timedelta(minutes=15) <= resumed.next_fires_at <= ended + timedelta(minutes=15)
    assert resumed.schedule_fields == mixed

    equal = await operations.agree_routine(CALLER, replace(edit, schedule=RoutineScheduleInput(interval_minutes=15)))
    assert equal.schedule_fields.minute == 30
    repaired = await operations.agree_routine(CALLER, replace(edit, schedule=RoutineScheduleInput(interval_minutes=20)))
    assert repaired.schedule_fields == IntervalSchedule(20)


def test_routine_cancellations_use_the_active_rows_already_read(routines):
    operations, ports = routines
    routine = Routine("routine", "ws", "Queue check", "Inspect the queue", None, IntervalSchedule(60),
                      "one", "routines:one", datetime.now(timezone.utc))
    ports.rows[routine.id] = routine
    first = CancelRoutine(operations.routine_for_cancel(routine.id))
    second = CancelRoutine(operations.routine_for_cancel(routine.id))
    operations.control_routine(CALLER, first)
    operations.control_routine(CALLER, second)
    assert ports.rows[routine.id].status == "cancelled"
    with pytest.raises(RoutineRejected, match="Routine is already cancelled") as refusal:
        operations.control_routine(CALLER, CancelRoutine(operations.routine_for_cancel(routine.id)))
    assert refusal.value.status == 400



@pytest.mark.asyncio
async def test_daily_minute_edit_rearms_at_nine_thirty_without_repeating_the_hour(routines):
    operations, _ = routines
    created = await operations.agree_routine(
        CALLER, CreateRoutine("Queue check", "Old task", "one", RoutineScheduleInput(9, 0)),
    )
    before = datetime.now(timezone.utc)
    edited = await operations.agree_routine(
        CALLER, EditRoutine(created.id, RoutineScheduleInput(minute=30), message="New task"),
    )
    after = datetime.now(timezone.utc)
    candidates = [at.replace(hour=9, minute=30, second=0, microsecond=0) for at in (before, after)]
    expected = {due if due > at else due + timedelta(days=1) for due, at in zip(candidates, (before, after))}

    assert edited.next_fires_at in expected
    assert edited.message == "New task"


@pytest.mark.asyncio
@pytest.mark.parametrize(("fields", "supplied"), [
    ({"status": "active"}, ("status",)),
    ({"context": "Use the saved instructions."}, ("context",)),
    ({"source_channel": "origin"}, ("source_channel_name",)),
    ({}, ()),
], ids=["status", "context", "source-room", "empty"])
async def test_routine_edit_preserves_advertised_fields_on_an_unchanged_patch(routines, fields, supplied):
    operations, ports = routines
    original = await operations.agree_routine(CALLER, CreateRoutine(
        "Queue check", "Inspect the queue", "one", RoutineScheduleInput(interval_minutes=60),
        context="Use the saved instructions.", channel="origin",
    ))
    edited = await operations.agree_routine(CALLER, EditRoutine(original.id, RoutineScheduleInput(), **fields))
    assert edited == original
    assert ports.supplied_fields[-1] == supplied
