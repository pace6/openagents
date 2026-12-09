import pytest
from sqlalchemy import select

from app.models import EventRecord


def post(client, workspace, body):
    return client.post('/v1/events', json={'network': workspace['id'], **body}, headers={
        'X-Workspace-Token': workspace['token'],
    })


def poll(client, workspace, **params):
    response = client.get('/v1/events', params={'network': workspace['id'], **params}, headers={
        'X-Workspace-Token': workspace['token'],
    })
    assert response.status_code == 200
    return response.json()['data']


def receipt(response, body):
    assert response.status_code == 200
    result = response.json()['data']
    assert set(result) == {'id', 'type', 'source', 'target', 'payload', 'metadata', 'timestamp'}
    assert {key: result[key] for key in ('type', 'source', 'target', 'payload', 'metadata')} == {
        key: body.get(key, {}) for key in ('type', 'source', 'target', 'payload', 'metadata')
    }
    assert result['timestamp'] > 0
    return result


def test_opaque_event_keeps_the_wire_and_before_after_cursors(client, workspace):
    body = {'type': 'extension.sample.recorded', 'source': 'service:sample', 'target': 'core',
            'visibility': 'public', 'metadata': {'label': 'known to the caller'}}
    results = []
    for value in (1, 2):
        event = {**body, 'payload': {'nested': ['opaque', value]}}
        results.append(receipt(post(client, workspace, event), event))
    event_type = body['type']
    first = poll(client, workspace, type=event_type, target='core', limit=1)
    assert (first['oldest_id'], first['newest_id'], first['has_more']) == (
        results[0]['id'], results[0]['id'], True,
    )
    assert first['events'] == [{**results[0], 'visibility': 'public'}]
    after = poll(client, workspace, type=event_type, target='core', after=first['newest_id'], limit=1)
    assert after['events'] == [{**results[1], 'visibility': 'public'}]
    assert (after['oldest_id'], after['newest_id'], after['has_more']) == (
        results[1]['id'], results[1]['id'], False,
    )
    before = poll(client, workspace, type=event_type, target='core', before=after['oldest_id'], limit=1)
    assert before['events'] == first['events']


@pytest.mark.parametrize(('kind', 'reason'), [
    ('workspace.message.recalled', 'Use the message recall endpoint'),
    ('workspace.thread.collaboration.updated', 'Use the thread collaboration settings endpoint'),
])
def test_raw_reserved_kind_is_rejected_without_a_record(client, db, workspace, kind, reason):
    response = post(client, workspace, {'type': kind, 'source': 'human:browser-19', 'target': 'core'})
    assert response.status_code == 403
    assert response.json()['message'] == reason
    assert db.scalars(select(EventRecord).where(EventRecord.network_id == workspace['id'], EventRecord.type == kind)).all() == []


def test_discover_keeps_the_advertised_mod_names(client, workspace):
    response = client.get('/v1/discover', params={'network': workspace['id']}, headers={
        'X-Workspace-Token': workspace['token'],
    })
    assert response.status_code == 200
    assert response.json()['data']['mods'] == ['mod/auth', 'mod/workspace', 'mod/persistence']
