import pytest
from sqlalchemy import select

from app.models import EventRecord


def post(client, workspace, body):
    return client.post('/v1/events', json={'network': workspace['id'], **body}, headers={
        'X-Workspace-Token': workspace['token'],
    })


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
