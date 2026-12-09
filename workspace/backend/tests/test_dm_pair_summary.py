"""DM_SUMMARY_TABLE read switch and the backfill, against PostgreSQL (the
backfill is PostgreSQL SQL; the trigger itself is covered in
test_dm_pair_summary_postgres.py)."""
import logging
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event

from app import cache
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.direct_chats import PostgresConversationTotals
from app.models import DmPairSummary, EventRecord
from app.services import dm_pair_summary

pytestmark = pytest.mark.postgres  # backfill_workspace uses a REPEATABLE READ snapshot and ON CONFLICT


@pytest.fixture
def memory_cache(monkeypatch, db):
    state = SimpleNamespace(store={}, aggregates=[])
    monkeypatch.setattr(cache, 'get_bytes', lambda key: state.store.get(key))
    monkeypatch.setattr(cache, 'set_bytes', lambda key, value, ttl: state.store.__setitem__(key, value))
    monkeypatch.setattr(cache, 'delete_key', lambda key: state.store.pop(key, None))
    monkeypatch.setattr(cache, '_lazy_client', lambda: None)
    monkeypatch.setattr(dm_pair_summary, '_backfilled', {})

    def capture(conn, cursor, statement, *args):
        if 'count(*)' in statement.lower():
            state.aggregates.append(statement)
    event.listen(db.bind, 'before_cursor_execute', capture)
    yield state
    event.remove(db.bind, 'before_cursor_execute', capture)


def dm(db, workspace, source, target, ts):
    db.add(EventRecord(id=str(uuid4()), network_id=workspace['id'], source=source, target=target, timestamp=ts,
                       type='workspace.message.posted', visibility='direct', payload={'content': 'x'}))
    db.commit()


def pairs(db, workspace):
    with open_read_scope(db, workspace['id']):
        return {(p.agent_a, p.agent_b): [p.last_ts, p.msg_count] for p in PostgresConversationTotals().pairs()}


def seed(db, workspace):
    now = int(time.time() * 1000)
    dm(db, workspace, 'openagents:alpha', 'openagents:beta', now - 900_000)
    dm(db, workspace, 'openagents:beta', 'openagents:alpha', now - 800_000)
    dm(db, workspace, 'human:adam@acme.test', 'openagents:alpha', now - 700_000)
    dm(db, workspace, 'human:system', 'openagents:alpha', now - 600_000)   # never counted


def test_backfill_matches_the_aggregate_and_runs_once(db, workspace, memory_cache):
    seed(db, workspace)
    expected = pairs(db, workspace)
    first = dm_pair_summary.backfill_workspace(db.bind, workspace['id'])
    assert first['pairs'] == 2
    assert dm_pair_summary.read_pairs(db, workspace['id']) == expected
    assert dm_pair_summary.backfill_workspace(db.bind, workspace['id'])['skipped'] == 'already backfilled'
    assert dm_pair_summary.read_pairs(db, workspace['id']) == expected


@pytest.mark.parametrize('mode', ['off', 'on', 'shadow'])
def test_the_mode_decides_which_source_serves(db, workspace, memory_cache, monkeypatch, caplog, mode):
    seed(db, workspace)
    if mode == 'off':
        monkeypatch.delenv('DM_SUMMARY_TABLE', raising=False)
        dm_pair_summary.backfill_workspace(db.bind, workspace['id'])
        db.query(DmPairSummary).update({DmPairSummary.msg_count: 99})   # would show if read
        db.commit()
        assert all(n < 99 for _, n in pairs(db, workspace).values())
    elif mode == 'on':
        monkeypatch.setenv('DM_SUMMARY_TABLE', 'on')
        expected = pairs(db, workspace)                 # not backfilled yet: existing path
        assert memory_cache.aggregates
        dm_pair_summary.backfill_workspace(db.bind, workspace['id'])
        memory_cache.aggregates.clear()
        memory_cache.store.clear()                      # no cached base: the old path would rescan
        assert pairs(db, workspace) == expected
        assert memory_cache.aggregates == [], 'served from the table'
    else:
        monkeypatch.setenv('DM_SUMMARY_TABLE', 'shadow')
        monkeypatch.setattr(dm_pair_summary, 'SHADOW_SAMPLE', 1.0)
        dm_pair_summary.backfill_workspace(db.bind, workspace['id'])
        expected = pairs(db, workspace)
        db.query(DmPairSummary).update({DmPairSummary.msg_count: 99})
        db.commit()
        memory_cache.store.clear()
        with caplog.at_level(logging.WARNING, logger='app.services.dm_pair_summary'):
            assert pairs(db, workspace) == expected
        assert 'shadow mismatch' in caplog.text
