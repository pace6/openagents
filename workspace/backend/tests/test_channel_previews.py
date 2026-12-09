"""Preview semantics on read-only PostgreSQL VALUES data.

The preview query is PostgreSQL SQL (a recursive CTE, LATERAL, and the literal
predicate of the partial preview index), so every case runs on PostgreSQL.
"""
import os

import pytest
from sqlalchemy import bindparam, cast, create_engine, select, text, union_all
from sqlalchemy.sql.util import ClauseAdapter

from app.business.room_names import ASSISTANT_ROOM_PREFIX
from app.models import EventRecord
from app.services import event_store
from app.services.event_store import DiscoveredChannels, EventStore, LatestEvent, Service, _dm_privacy_clause
from app.services.event_store import _latest_channel_query as latest_channel_query

WID = '11111111-1111-4111-8111-111111111111'
OTHER = '22222222-2222-4222-8222-222222222222'
ME = 'me@example.test'


@pytest.fixture
def query_db():
    if os.getenv('OPENAGENTS_TEST_POSTGRES_READONLY') != '1':
        pytest.skip('requires opt-in read-only PostgreSQL connection')
    from app.config import config
    engine = create_engine(config.DATABASE_URL)
    with engine.connect() as conn:
        conn.execute(text('SET TRANSACTION READ ONLY'))
        conn.execute(text("SET LOCAL statement_timeout='5s'"))
        yield conn
        conn.rollback()
    engine.dispose()


def preview_events(rows):
    table = EventRecord.__table__
    # Synthetic rows never touch production tables.
    columns = [c for c in table.c if c.name != 'created_at']
    def value(i, c, row):
        param = bindparam(f'r{i}_{c.name}', row[c.name], type_=c.type)
        return cast(param, c.type).label(c.name)
    selects = [select(*(value(i, c, row) for c in columns)) for i, row in enumerate(rows)]
    return (union_all(*selects) if len(selects) > 1 else selects[0]).cte('fixture_events')


def previews(conn, rows, prefix='workspace.message', human=False):
    events = preview_events(rows)
    filters = []
    if human:
        filters = [events.c.target != 'channel/private',
                   ClauseAdapter(events, adapt_on_names=True).traverse(_dm_privacy_clause(ME))]
    query = latest_channel_query(WID, prefix, filters, events=events)
    return {r.target: dict(r._mapping) for r in conn.execute(query)}


def message(id, target='channel/legacy', timestamp=1, **kw):
    return dict(id=id, network_id=WID, target=target, timestamp=timestamp,
                type=kw.pop('type', 'workspace.message.posted'),
                source=kw.pop('source', 'openagents:bot'),
                visibility=kw.pop('visibility', 'channel'),
                payload={'content': id, 'large': 'x' * 1000}, metadata={'id': id}, **kw)


@pytest.mark.parametrize('prefix,human', [
    *((prefix, False) for prefix in ('workspace.message', 'workspace.message.posted', '')),
    ('workspace.message', True),
])
def test_latest_visible_event_old_legacy_channels_type_and_workspace(query_db, prefix, human, monkeypatch):
    rows = [message('old'), message('new', timestamp=2),
            message('private', 'channel/private'),
            message('control', timestamp=10, type='workspace.control'),
            message('foreign', timestamp=20),
            message('nonchannel', 'human:someone@example.test', 30),
            message('private-new', 'channel/private', 40),
            message('visible', 'channel/filter', 1, visibility=None),
            message('hidden', 'channel/filter', 2, visibility='direct', source='human:other@example.test'),
            message('mine', 'channel/own', 2, visibility='direct', source='human:' + ME),
            message('unicode', 'channel/你好/child', 1),
            message('prefix-child', 'channel/subtype', 1, type='workspace.message.posted.extra'),
            message('assistant-note', f'channel/{ASSISTANT_ROOM_PREFIX}private', 50)]
    rows[4]['network_id'] = OTHER
    events = preview_events(rows)

    def use_fixture_events(workspace_id, type_prefix, visibility_filters):
        adapter = ClauseAdapter(events, adapt_on_names=True)
        return latest_channel_query(workspace_id, type_prefix, tuple(map(adapter.traverse, visibility_filters)),
                                    events=events)

    monkeypatch.setattr(event_store, '_latest_channel_query', use_fixture_events)
    store = EventStore(query_db, WID, Service())
    hidden = frozenset({'private'}) if human else None
    addresses = (f'human:{ME}',) if human else None
    visible = store.read_latest_by_room(DiscoveredChannels(), LatestEvent(prefix, hidden, addresses))
    got = {row.target: dict(row._mapping) for row in visible}
    expected = {'channel/legacy': 'new' if prefix else 'control',
                'channel/filter': 'visible' if human else 'hidden',
                'channel/own': 'mine', 'channel/你好/child': 'unicode',
                'channel/subtype': 'prefix-child'}
    if not human:
        expected['channel/private'] = 'private-new'
    assert {k: r['id'] for k, r in got.items()} == expected
    for row in got.values():
        assert row['payload']['content'] == row['id']
        assert row['metadata'] == {'id': row['id']}


def test_equal_timestamps_use_stable_id_tiebreak(query_db):
    got = previews(query_db, [message('a'), message('z'), message('b')])
    assert got['channel/legacy']['id'] == 'z'


@pytest.mark.parametrize('kind', ['other-workspace', 'no-channels', 'no-matching-type', 'hidden-only'])
def test_empty_result(query_db, kind):
    row = message('one')
    if kind == 'other-workspace':
        row['network_id'] = OTHER
    elif kind == 'no-channels':
        row['target'] = 'agent/one'
    elif kind == 'no-matching-type':
        row['type'] = 'control'
    else:
        row['target'] = 'channel/private'
    assert previews(query_db, [row], human=True) == {}
