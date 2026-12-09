"""Adapter contracts for guest posting budgets."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from app.business.guest_posting import FullBudget, Guest, GuestBudgetLimits, GuestLink
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.guest_links import PostgresGuestBudgets
from app.models import ThreadGuest, ThreadGuestLink
from tests.test_scheduler_adapters import networks  # noqa: F401


@pytest.mark.postgres
@pytest.mark.parametrize(("started", "count", "full", "charged"), [
    pytest.param(None, 0, None, 1, id="first-post"),
    pytest.param(timedelta(minutes=30), 1, None, 2, id="in-the-window"),
    pytest.param(timedelta(minutes=30), 2, FullBudget.GUEST, None, id="spent"),
    pytest.param(timedelta(minutes=61), 2, None, 1, id="window-restarts"),
])
def test_budgets_are_checked_under_a_row_lock_and_charged_in_the_hour(db, networks, started, count, full, charged):
    """GuestBudgets reads both budgets under PostgreSQL's FOR NO KEY UPDATE row lock (today's
    with_for_update(key_share=True)) and charges at the check's times: a window older than the hour restarts at 1."""
    workspace, _ = networks
    now = datetime.now(timezone.utc)
    db.add(ThreadGuestLink(id="link", workspace_id=workspace, channel_name="jam", token="token",
                           created_by="share:anonymous"))
    db.flush()
    db.add(ThreadGuest(id="maya", link_id="link", display_name="Maya", session_hash="hash",
                       post_window_started_at=now - started if started else None, post_window_count=count))
    db.commit()
    link = GuestLink("link", workspace, "jam", False, True, True, False, "link", (), True, "none", True, True)
    guest = Guest("maya", "Maya", "guest-maya@guest.invalid", False, True)
    limits = GuestBudgetLimits(guest_per_hour=2)
    statements = []

    def record(connection, cursor, statement, *args):
        statements.append(statement)

    connection = db.connection()
    event.listen(connection, "before_cursor_execute", record)
    try:
        with open_read_scope(db, workspace):
            budgets = PostgresGuestBudgets()
            check = budgets.available(guest, link, limits)
            locked = [s for s in statements if s.rstrip().endswith("FOR NO KEY UPDATE")]
            result = budgets.charge(guest, link, limits, check) if check.full is None else None
            db.commit()
    finally:
        event.remove(connection, "before_cursor_execute", record)

    assert check.full == full
    assert len(locked) == (1 if full else 2)
    if full:
        return
    assert result is None
    row = db.get(ThreadGuest, "maya")
    assert row.post_window_count == charged
    assert row.last_seen_at == check.link_at
    if charged == 1:
        assert row.post_window_started_at == check.guest_at
    assert db.get(ThreadGuestLink, "link").post_window_started_at == check.link_at
