"""Exercise the production JSONB aggregate on synthetic rows, without DB writes.

Opt in with OPENAGENTS_TEST_POSTGRES_READONLY=1 and DATABASE_URL pointing at
PostgreSQL. Every query is a read-only transaction; a VALUES CTE shadows events.
The usual SQLite suite skips these PostgreSQL-specific cases.
"""
import json
import os
from dataclasses import astuple

import pytest
from sqlalchemy import create_engine, text
from app.business.room_list import UNREAD_CAP
from app.infrastructure.postgres.conversations import PostgresMessages, open_read_scope
from app.services.unread_window import unread_cutoff_ms

pytestmark = pytest.mark.skipif(
    os.getenv('OPENAGENTS_TEST_POSTGRES_READONLY') != '1',
    reason='requires opt-in read-only PostgreSQL connection',
)
WID = '11111111-1111-4111-8111-111111111111'
OTHER_WID = '22222222-2222-4222-8222-222222222222'
ME = 'adam@acme.test'
OTHER = 'mia@acme.test'


@pytest.fixture(autouse=True)
def frozen_unread_clock(monkeypatch):
    from app.services.unread_window import UNREAD_WINDOW_MS
    monkeypatch.setattr('app.services.unread_window.time', lambda: UNREAD_WINDOW_MS / 1000)


@pytest.fixture
def pg():
    from app.config import config
    engine = create_engine(config.DATABASE_URL)
    with engine.connect() as conn:
        conn.execute(text('SET TRANSACTION READ ONLY'))
        conn.execute(text("SET LOCAL statement_timeout='5s'"))
        yield conn
        conn.rollback()
    engine.dispose()


def message(**changes):
    row = dict(network_id=WID, target='channel/a', type='workspace.message.posted',
               timestamp=101, visibility='channel', source='openagents:bot',
               payload={'content': 'hello', 'message_type': 'chat'}, metadata={})
    kind = changes.pop('kind', None)
    row.update(changes)
    if kind:
        row['payload'] = {**row['payload'], 'message_type': kind}
    return row


def summarize(pg, rows, markers=None, viewer=ME):
    columns = ('network_id', 'target', 'type', 'timestamp', 'visibility', 'source', 'payload', 'metadata')
    casts = ('uuid', 'text', 'text', 'bigint', 'text', 'text', 'jsonb', 'jsonb')
    values, params = [], {}
    for i, row in enumerate(rows):
        values.append('(' + ','.join(f'CAST(:event_{i}_{c} AS {t})' for c, t in zip(columns, casts)) + ')')
        params.update({f'event_{i}_{c}': json.dumps(row[c]) if t == 'jsonb' else row[c]
                       for c, t in zip(columns, casts)})
    prefix = f"WITH events({','.join(columns)}) AS (VALUES {','.join(values)}) "

    class SyntheticSession:
        def get_bind(self):
            return pg

        def execute(self, query, bindings):
            return pg.execute(text(prefix + str(query)), {**params, **bindings})

    with open_read_scope(SyntheticSession(), WID):
        return PostgresMessages(None).room_activity(markers if markers is not None else {'a': 100},
                                                    viewer, unread_cutoff_ms(), UNREAD_CAP)


def boundaries():
    return [message(timestamp=100),
            message(timestamp=103),
            message(timestamp=105, visibility='direct'),
            message(timestamp=106, visibility=None),
            message(timestamp=107, network_id=OTHER_WID),
            message(timestamp=108, type='workspace.message.posted.extra'),
            message(timestamp=109, target='channel/hidden'),
            message(timestamp=200, target='channel/b'),
            message(timestamp=201, target='channel/b')]


def incoming():
    return [message(timestamp=101, source='human:user', payload={'content': 'hello', 'message_type': 'chat',
                                                                    'sender_id': ME}),
            message(timestamp=102, source=f'human:{OTHER}'),
            message(timestamp=103, kind='thinking'),
            message(timestamp=104, kind='status'),
            message(timestamp=105, metadata={'requester_email': ME}),
            message(timestamp=106, metadata={'requester_email': OTHER}),
            message(timestamp=107, source=f'human:{OTHER}', visibility='direct')]


def capped():
    return [message(timestamp=101, metadata={'requester_email': ME}),
            *(message(timestamp=ts, source=f'human:{OTHER}') for ts in range(102, 102 + UNREAD_CAP + 50))]


@pytest.mark.parametrize('rows,markers,expected', [
    (boundaries(), {'a': 100, 'b': 200, 'empty': 0}, {'a': (100, 1), 'b': (200, 1), 'empty': (0, 0)}),
    (incoming(), {'a': 100}, {'a': (100, 3, 105)}),
    (incoming(), {'a': 105}, {'a': (105, 1, None)}),
    (capped(), {'a': 100}, {'a': (100, UNREAD_CAP, None)}),
    ([*capped(), message(timestamp=1000, metadata={'requester_email': ME})], {'a': 100},
     {'a': (100, UNREAD_CAP, 1000)}),
], ids=['boundaries', 'own-sender-kinds-and-completion', 'after-the-completion',
        'stops-at-the-cap', 'completion-among-the-capped'])
def test_marker_boundaries_visibility_workspace_type_and_completion(pg, rows, markers, expected):
    got = summarize(pg, rows, markers)
    assert {room: astuple(row)[:len(expected[room])] for room, row in got.items()} == expected


def test_thirty_day_window_and_read_marker_boundaries(pg, monkeypatch):
    from app.services.unread_window import UNREAD_WINDOW_MS
    cutoff = 1_800_000_000_000
    monkeypatch.setattr('app.services.unread_window.time', lambda: (cutoff + UNREAD_WINDOW_MS) / 1000)
    rows = [message(timestamp=at, metadata={'requester_email': ME}) for at in (cutoff - 1, cutoff, cutoff + 1)]
    assert astuple(summarize(pg, rows)['a']) == (100, 2, cutoff + 1)
    assert summarize(pg, rows, {'a': cutoff})['a'].unread_count == 1
    assert summarize(pg, rows, {'a': cutoff + 1})['a'].unread_count == 0
    monkeypatch.setattr('app.services.unread_window.time', lambda: (cutoff + UNREAD_WINDOW_MS + 2) / 1000)
    assert astuple(summarize(pg, rows)['a']) == (100, 0, None)
