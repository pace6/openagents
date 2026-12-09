"""Incremental, workspace-wide DM totals stay exact."""
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event

from app import cache
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.direct_chats import PostgresConversationTotals
from app.models import EventRecord
from app.services import dm_summary
from app.services.event_store import _conversation_pairs_query as conversation_pairs_query
from app.services.poll_queries import dm_generation, dm_rewrite_generation


@pytest.fixture
def memory_cache(monkeypatch, db):
    state = SimpleNamespace(store={}, queries=[], now=time.time())
    monkeypatch.setattr(cache, 'get_bytes', lambda key: state.store.get(key))
    monkeypatch.setattr(cache, 'set_bytes', lambda key, value, ttl: state.store.__setitem__(key, value))
    monkeypatch.setattr(cache, 'delete_key', lambda key: state.store.pop(key, None))
    monkeypatch.setattr(cache, '_lazy_client', lambda: None)
    monkeypatch.setattr(dm_summary.time, 'time', lambda: state.now)

    def capture(conn, cursor, statement, *args):
        if 'msg_count' in statement:
            state.queries.append(statement)
    event.listen(db.bind, 'before_cursor_execute', capture)
    yield state
    event.remove(db.bind, 'before_cursor_execute', capture)


def dm(db, workspace, source, target, ts, message_type='chat'):
    row = EventRecord(id=str(uuid4()), network_id=workspace['id'], source=source, target=target, timestamp=ts,
                      type='workspace.message.posted', visibility='direct',
                      payload={'content': 'x', 'message_type': message_type})
    db.add(row)
    db.commit()
    return row


def totals(db, workspace, state):
    return dm_summary.workspace_pairs(db, workspace['id'], dm_generation(workspace['id']),
                                      dm_rewrite_generation(workspace['id']))


def adapter_pairs(db, workspace):
    with open_read_scope(db, workspace['id']):
        return {(p.agent_a, p.agent_b): [p.last_ts, p.msg_count] for p in PostgresConversationTotals().pairs()}


def aggregate(db, workspace):
    return {(r.agent_a, r.agent_b): [r.last_ts, r.msg_count]
            for r in db.execute(conversation_pairs_query(workspace['id'], 1_000_000, None, []))}


@pytest.mark.postgres  # the base rebuild sets a PostgreSQL statement timeout
@pytest.mark.parametrize('change', ['late-row-before-the-base', 'deleted-dm', 'status-dm',
                                    'new-dm-after-the-stale-window', 'lost-generation-key'])
def test_the_totals_equal_the_aggregate_after_each_change(db, workspace, memory_cache, change):
    now_ms = int(memory_cache.now * 1000)
    alpha, beta = 'openagents:alpha', 'openagents:beta'
    if change == 'late-row-before-the-base':
        dm(db, workspace, alpha, beta, now_ms - 300_000)
        adapter_pairs(db, workspace)
        dm(db, workspace, alpha, beta, now_ms - 400_000)   # committed late, old timestamp
        memory_cache.now += dm_summary.BASE_MAX_AGE_SECONDS + 1
    elif change == 'deleted-dm':
        dm(db, workspace, alpha, beta, now_ms - 300_000)
        gone = dm(db, workspace, alpha, beta, now_ms - 200_000)
        adapter_pairs(db, workspace)
        db.delete(gone)
        db.commit()
        memory_cache.now += dm_summary.MERGED_MAX_STALE_SECONDS + 1
    elif change == 'status-dm':
        dm(db, workspace, alpha, beta, now_ms, 'status')
    elif change == 'new-dm-after-the-stale-window':
        me = 'human:adam@acme.test'
        dm(db, workspace, me, 'openagents:mine', now_ms + 100)
        adapter_pairs(db, workspace)
        db.add(EventRecord(id=str(uuid4()), network_id=workspace['id'], source='openagents:mine',
                           target='channel/general', timestamp=now_ms + 150, type='workspace.message.posted',
                           visibility='channel', payload={'content': 'hello'}))
        db.commit()
        dm(db, workspace, 'openagents:mine', me, now_ms + 200)
        memory_cache.now += dm_summary.MERGED_MAX_STALE_SECONDS + 1
    else:
        # A summary cached before the workspace's first DM write...
        db.execute(EventRecord.__table__.insert().values(
            id=str(uuid4()), network_id=workspace['id'], source='human:adam@acme.test', target='openagents:mine',
            timestamp=now_ms + 100, type='workspace.message.posted', visibility='direct', payload={'content': 'first'}))
        db.commit()
        adapter_pairs(db, workspace)
        # ...must not become current again when a later generation is evicted.
        dm(db, workspace, 'openagents:mine', 'human:adam@acme.test', now_ms + 200)
        for key in [k for k in memory_cache.store if k.startswith('v1events:dm-generation:')]:
            del memory_cache.store[key]
        memory_cache.now += dm_summary.MERGED_MAX_STALE_SECONDS + 1
    assert adapter_pairs(db, workspace) == aggregate(db, workspace)


class FakeLock:
    held = set()

    def __init__(self, name):
        self.name = name

    def acquire(self, blocking=True, blocking_timeout=None):
        if self.name in FakeLock.held:
            return False
        FakeLock.held.add(self.name)
        return True

    def release(self):
        FakeLock.held.discard(self.name)


def test_cold_history_contender_returns_immediately_without_a_duplicate_scan(db, workspace, memory_cache, monkeypatch):
    waits = []
    class RecordingLock(FakeLock):
        def acquire(self, blocking=True, blocking_timeout=None):
            if self.name == dm_summary._key('base', workspace['id']) + ':rebuild':
                waits.append((blocking, blocking_timeout))
            return super().acquire(blocking, blocking_timeout)
    FakeLock.held = {dm_summary._key('base', workspace['id']) + ':rebuild'}
    monkeypatch.setattr(cache, '_lazy_client', lambda: SimpleNamespace(lock=lambda name, **kw: RecordingLock(name)))
    try:
        with pytest.raises(dm_summary.SummaryWarmingError):
            totals(db, workspace, memory_cache)
        assert not memory_cache.queries
        assert waits == [(False, None)], 'no wait while an authenticated request owns a DB connection'
    finally:
        FakeLock.held.clear()
