import asyncio
from functools import partial
from unittest.mock import Mock

import pytest

from app.boundary.conversations import bind_deferred_routing
from app.business.conversations import AsyncEffect
from app.infrastructure.postgres.conversations import PostgresUnitOfWork, open_read_scope
from app.read_composition import RoomFollowUpRunner, schedule_effects


def test_effect_is_scheduled_after_commit():
    session = Mock()
    pending = []
    effect = Mock()
    work = PostgresUnitOfWork(pending.append)
    with open_read_scope(session, "space"):
        work.open()
        work.after_commit(effect)
        assert pending == []
        work.commit()
        session.commit.assert_called_once_with()
        effect.assert_not_called()
    pending.pop()()
    effect.assert_called_once_with()


def test_rollback_discards_effects():
    session, schedule, effect = Mock(), Mock(), Mock()
    work = PostgresUnitOfWork(schedule)
    with open_read_scope(session, "space"):
        work.open()
        work.after_commit(effect)
        work.rollback()
        work.commit()
    session.rollback.assert_called_once_with()
    session.commit.assert_not_called()
    schedule.assert_not_called()


def test_a_failed_commit_discards_effects():
    session, schedule, effect = Mock(), Mock(), Mock()
    session.commit.side_effect = [OSError("database connection lost"), None]
    work = PostgresUnitOfWork(schedule)
    with open_read_scope(session, "space"):
        work.open()
        work.after_commit(effect)
        with pytest.raises(OSError, match="database connection lost"):
            work.commit()
        work.rollback()
        work.commit()
    session.rollback.assert_called_once_with()
    session.commit.assert_called_once_with()
    schedule.assert_not_called()


def test_effect_failure_does_not_fail_operation_or_block_later_effects(caplog):
    session, later = Mock(), Mock()
    work = PostgresUnitOfWork(lambda run: run())
    with open_read_scope(session, "space"):
        work.open()
        work.after_commit(Mock(side_effect=OSError("Redis unavailable")))
        work.after_commit(later)
        work.commit()
    session.commit.assert_called_once_with()
    later.assert_called_once_with()
    assert "Conversation effect failed after commit" in caplog.text


def test_async_delivery_follows_commit_and_a_failure_does_not_block_other_effects(caplog):
    session = Mock()
    pending = []
    work = PostgresUnitOfWork(pending.append)
    ran = []

    async def fail_delivery():
        ran.append("delivery")
        raise OSError("hosted runtime unavailable")

    with open_read_scope(session, "space"):
        work.open()
        work.after_commit(lambda: ran.append("publish"))
        work.after_commit(AsyncEffect(fail_delivery))
        work.after_commit(lambda: ran.append("later effect"))
        assert pending == ran == []
        work.commit()
        session.commit.assert_called_once_with()
        assert ran == []

    asyncio.run(pending.pop()())
    assert ran == ["publish", "delivery", "later effect"]
    assert "hosted runtime unavailable" in caplog.text


def test_read_only_work_does_not_commit():
    session, schedule = Mock(), Mock()
    with open_read_scope(session, "space"):
        work = PostgresUnitOfWork(schedule)
        work.open()
        work.commit()
    session.commit.assert_not_called()
    schedule.assert_not_called()


def test_sync_scheduler_refuses_async_effects(monkeypatch):
    async def effect():
        pytest.fail("The sync effects worker must not run this coroutine")

    submit = Mock()
    monkeypatch.setattr("app.read_composition._effects.submit", submit)
    with pytest.raises(TypeError, match="require an async scheduler"):
        schedule_effects(effect)
    submit.assert_not_called()


@pytest.mark.parametrize("bind", [bind_deferred_routing, partial(RoomFollowUpRunner, tasks=Mock())],
                         ids=["deferred routing", "room follow-ups"])
def test_startup_binding_rejects_the_sync_scheduler_for_routing(bind):
    with pytest.raises(TypeError, match="requires an async effect scheduler"):
        bind(Mock(), run=schedule_effects)


def test_read_only_confirmation_releases_its_locks_without_a_commit():
    session, schedule = Mock(), Mock()
    with open_read_scope(session, "space"):
        work = PostgresUnitOfWork(schedule)
        work.open()
        work.release_read_locks()
        work.commit()
        work.open()
        work.commit()
    session.rollback.assert_called_once_with()
    session.commit.assert_not_called()
    schedule.assert_not_called()
