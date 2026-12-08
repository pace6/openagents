"""Concurrent Routine edits and cancellations through the production routes."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.models import RoutineRecord
from app.services import agent_stream, router_model
from tests.characterization_helpers import machine, published_share, saved, share_token
from tests.postgres_helpers import pg  # noqa: F401
from tests.scheduler_helpers import delivery, new_routine, route  # noqa: F401


@pytest.fixture
def provider(monkeypatch):
    waiting, release = Event(), Event()

    def generate(**_):
        waiting.set()
        assert release.wait(5)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Edited instructions"))])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=generate)))
    monkeypatch.setattr(router_model, "get_router_api_key", lambda: "test-key")
    monkeypatch.setattr(router_model, "get_llm_client", lambda: (client, "openai"))
    return waiting, release


def edit(client, workspace, routine_id, **fields):
    return client.patch(f"/v1/routines/{routine_id}", headers=machine(workspace),
                        json={"network": workspace["id"], **fields})


def test_repeated_active_field_refreshes_the_panel_without_undoing_a_cancellation(
    client, workspace, pg, provider, delivery,
):
    """Smoke: Routines.save, Routines.for_cancel and the commit hook refresh the UI without undoing a
    concurrent cancellation.
    """
    routine_id = saved(new_routine(client, workspace))["id"]
    waiting, release = provider
    delivery.events.clear()

    with ThreadPoolExecutor(max_workers=1) as worker:
        changed = worker.submit(edit, client, workspace, routine_id, message="New task", status="active")
        try:
            assert waiting.wait(5)
            assert saved(client.delete(f"/v1/routines/{routine_id}", headers=machine(workspace))) == {
                "id": routine_id, "status": "cancelled",
            }
            delivery.events.clear()
        finally:
            release.set()
        answer = saved(changed.result(timeout=10))

    assert (answer["status"], answer["message"]) == ("cancelled", "New task")
    with Session(pg) as reader:
        row = reader.get(RoutineRecord, routine_id)
        assert (row.status, row.message, row.context) == ("cancelled", "New task", "Edited instructions")
    assert (agent_stream.ui_wake_channel(workspace["id"]), {"topics": ["routines"]}) in delivery.events


def test_daily_minute_edit_racing_interval_edit_preserves_the_stored_mixed_schedule(
    client, pg, provider, delivery,
):
    """Smoke: Routines.save and Routines.get preserve the committed mixed schedule across racing
    edits.
    """
    share = published_share(client)
    workspace = {"id": share["workspaceId"], "token": share["token"]}
    routine_id = saved(new_routine(client, workspace, source="pr-reviewer", source_channel=share["channel"]["name"],
                                   interval_minutes=None, hour=9, minute=0))["id"]
    waiting, release = provider
    with ThreadPoolExecutor(max_workers=1) as worker:
        changed = worker.submit(edit, client, workspace, routine_id, message="New task", minute=30)
        try:
            assert waiting.wait(5)
            interval = saved(edit(client, workspace, routine_id, interval_minutes=15))
            assert (interval["schedule_interval_minutes"], interval["schedule_minute"]) == (15, None)
        finally:
            before_daily = datetime.now(timezone.utc)
            release.set()
        answer = saved(changed.result(timeout=10))
        after_daily = datetime.now(timezone.utc)

    def following_0930(at):
        today = at.replace(hour=9, minute=30, second=0, microsecond=0)
        return today if today > at else today + timedelta(days=1)

    assert datetime.fromisoformat(answer["next_fires_at"]) in {following_0930(before_daily), following_0930(after_daily)}

    with Session(pg) as reader:
        row = reader.get(RoutineRecord, routine_id)
        assert (row.schedule_hour, row.schedule_minute, row.schedule_days, row.schedule_interval_minutes) == (None, 30, None, 15)
        assert row.message == "New task"
        assert row.next_fires_at.isoformat() == answer["next_fires_at"]

    full, = saved(client.get(route(workspace, "routines"), headers=machine(workspace)))["routines"]
    fields = ("schedule_hour", "schedule_minute", "schedule_days", "schedule_interval_minutes")
    assert tuple(answer[key] for key in fields) == tuple(full[key] for key in fields) == (None, 30, None, 15)
    resources = saved(client.get(f"/v1/guest-links/public/{share_token(share)}/resources"))
    projected, = resources["routines"]
    assert (projected["scheduleHour"], projected["scheduleMinute"], projected["scheduleDays"],
            projected["scheduleIntervalMinutes"]) == (None, 30, None, 15)
    assert saved(client.get(route(workspace, f"routines/{routine_id}/runs"), headers=machine(workspace))) == {"runs": []}
    assert saved(client.post(route(workspace, f"routines/{routine_id}/run"), headers=machine(workspace))) == {"status": "queued"}

    assert saved(edit(client, workspace, routine_id, status="paused"))["status"] == "paused"
    before_resume = datetime.now(timezone.utc)
    resumed = saved(edit(client, workspace, routine_id, status="active"))
    after_resume = datetime.now(timezone.utc)
    next_interval = datetime.fromisoformat(resumed["next_fires_at"])
    assert before_resume + timedelta(minutes=15) <= next_interval <= after_resume + timedelta(minutes=15)
    assert tuple(resumed[key] for key in fields) == (None, 30, None, 15)
    with Session(pg) as reader:
        assert reader.get(RoutineRecord, routine_id).next_fires_at == next_interval

    unchanged = saved(edit(client, workspace, routine_id, interval_minutes=15))
    assert unchanged["schedule_minute"] == 30
    repaired = saved(edit(client, workspace, routine_id, interval_minutes=20))
    assert tuple(repaired[key] for key in fields) == (None, None, None, 20)


def test_concurrent_deletes_both_decide_on_the_active_row_they_read(client, workspace, pg):
    """Smoke: Routines.for_cancel and Routines.save preserve both cancellation receipts from their
    original reads.
    """
    routine_id = saved(new_routine(client, workspace))["id"]
    path, headers = f"/v1/routines/{routine_id}", machine(workspace)
    second_read, release_second = Event(), Event()

    def hold_second_read(_conn, _cursor, statement, _params, _context, _many):
        if (not second_read.is_set()
                and statement.startswith("SELECT routines.") and "FROM routines" in statement):
            second_read.set()
            assert release_second.wait(5)

    event.listen(pg, "after_cursor_execute", hold_second_read)
    receipt = {"id": routine_id, "status": "cancelled"}
    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            second = worker.submit(client.delete, path, headers=headers)
            try:
                assert second_read.wait(5)
                assert saved(client.delete(path, headers=headers)) == receipt
            finally:
                release_second.set()
            assert saved(second.result(timeout=10)) == receipt
    finally:
        event.remove(pg, "after_cursor_execute", hold_second_read)

    with Session(pg) as reader:
        assert reader.get(RoutineRecord, routine_id).status == "cancelled"
    repeated = client.delete(path, headers=headers)
    assert repeated.status_code == 400 and repeated.json()["message"] == "Routine is already cancelled"
