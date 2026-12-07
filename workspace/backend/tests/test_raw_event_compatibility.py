import pytest
from sqlalchemy import select

from app.models import Channel, EventRecord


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


def test_raw_browser_presence_keeps_all_three_events_and_connection_fields(client, workspace):
    body = {'source': 'human:browser-19', 'target': 'core', 'visibility': 'network',
            'payload': {'user_id': 'browser-19', 'user_name': 'Reader', 'sender_type': 'human'}}
    results = []
    for action in ('joined', 'heartbeat', 'left'):
        event = {**body, 'type': f'workspace.user.{action}'}
        results.append(receipt(post(client, workspace, event), event))
    page = poll(client, workspace, type='workspace.user', sort='desc', limit=200)
    assert page['events'] == [{**event, 'visibility': 'network'} for event in reversed(results)]
    assert (page['oldest_id'], page['newest_id'], page['has_more']) == (
        results[0]['id'], results[-1]['id'], False,
    )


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


def test_legacy_message_prefix_updates_room_activity_without_posting_a_message(client, db, workspace):
    name = workspace['channel']['name']
    channel = db.scalar(select(Channel).where(Channel.workspace_id == workspace['id'], Channel.name == name))
    channel.last_event_at = 1
    db.commit()
    body = {'type': 'workspace.message.legacy_activity', 'source': 'service:sample', 'target': f'channel/{name}',
            'payload': {'label': 'activity'}}
    result = receipt(post(client, workspace, body), body)
    db.refresh(channel)
    assert channel.last_event_at == result['timestamp']
    assert poll(client, workspace, channel=name, type=body['type'])['events'] == [
        {**result, 'visibility': 'channel'},
    ]


@pytest.mark.parametrize(('kind', 'reason'), [
    ('workspace.message.recalled', 'Use the message recall endpoint'),
    ('workspace.thread.collaboration.updated', 'Use the thread collaboration settings endpoint'),
])
def test_raw_reserved_kind_is_rejected_without_a_record(client, db, workspace, kind, reason):
    response = post(client, workspace, {'type': kind, 'source': 'human:browser-19', 'target': 'core'})
    assert response.status_code == 403
    assert response.json()['message'] == reason
    assert db.scalars(select(EventRecord).where(EventRecord.network_id == workspace['id'], EventRecord.type == kind)).all() == []


def test_raw_legacy_broadcast_reaches_both_inboxes(client, workspace):
    response = client.post('/v1/join', headers={'X-Workspace-Token': workspace['token']}, json={
        'agent_name': 'agent-beta', 'token': workspace['token'], 'network': workspace['id'],
    })
    assert response.status_code == 200
    body = {'type': 'workspace.message.posted', 'source': 'human:sender', 'target': 'core',
            'visibility': 'network', 'payload': {'content': 'Compatibility broadcast'}}
    result = post(client, workspace, body)
    assert result.status_code == 200
    saved = result.json()['data']
    assert saved['target'] == 'core'
    assert 'target_agents' not in saved['metadata']
    for agent in ('agent-alpha', 'agent-beta'):
        page = poll(client, workspace, type=body['type'], target_agents=agent)
        assert page['events'] == [{**saved, 'visibility': 'network'}]
        assert page['next_cursor'] == saved['id']


def test_raw_room_message_bypasses_the_opaque_event_port(client, db, workspace, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    reject_opaque = Mock(side_effect=AssertionError("a room message reached the opaque event port"))
    monkeypatch.setattr("app.boundary.network_events._workspace_events",
                        SimpleNamespace(record_network_event=reject_opaque))
    body = {"type": "workspace.message.posted", "source": "human:sender",
            "target": f"channel/{workspace['channel']['name']}", "payload": {"content": "Hello room"}}

    response = post(client, workspace, body)

    assert response.status_code == 200
    identifier = response.json()["data"]["id"]
    saved = db.scalars(select(EventRecord).where(EventRecord.id == identifier)).one()
    assert (saved.type, saved.target, saved.payload["content"]) == (body["type"], body["target"], "Hello room")
    reject_opaque.assert_not_called()


def test_discover_keeps_the_advertised_mod_names(client, workspace):
    response = client.get('/v1/discover', params={'network': workspace['id']}, headers={
        'X-Workspace-Token': workspace['token'],
    })
    assert response.status_code == 200
    assert response.json()['data']['mods'] == ['mod/auth', 'mod/workspace', 'mod/persistence']
