import uuid
import pytest
from app.models import EventRecord
from app.services.thread_activity import reply_requester

ME = 'adam@acme.test'
OTHER = 'mia@acme.test'


def event(db, workspace, channel, source, timestamp, *, kind='chat', metadata=None, payload=None, visibility='channel'):
    row = EventRecord(id=str(uuid.uuid4()), network_id=workspace['id'], target=f'channel/{channel}',
                      source=source, type='workspace.message.posted', timestamp=timestamp,
                      visibility=visibility, payload={'content': 'Message', 'message_type': kind, **(payload or {})},
                      metadata_=metadata or {})
    db.add(row)
    db.flush()
    return row


def test_requester_survives_human_conversation_and_can_follow_explicit_parent(db, workspace):
    ch = workspace['channel']['name']
    original = event(db, workspace, ch, 'human:user', 100,
                     payload={'sender_id': ME}, metadata={'target_agents': ['agent-alpha']})
    event(db, workspace, ch, f'human:{OTHER}', 101, metadata={'target_agents': ['__no_response__']})
    assert reply_requester(db, workspace['id'], 'openagents:agent-alpha', f'channel/{ch}', {}) == ME
    newer = event(db, workspace, ch, f'human:{OTHER}', 102, metadata={'target_agents': ['agent-alpha']})
    assert reply_requester(db, workspace['id'], 'openagents:agent-alpha', f'channel/{ch}', {}) is None
    assert reply_requester(db, workspace['id'], 'openagents:agent-alpha', f'channel/{ch}', {'in_reply_to': original.id}) == ME
    assert reply_requester(db, workspace['id'], 'openagents:unknown', f'channel/{ch}', {}) is None
    assert reply_requester(db, workspace['id'], 'openagents:agent-alpha', 'channel/another', {'in_reply_to': newer.id}) is None


@pytest.mark.parametrize('markers', ['[]', '{"thread": -1}', '{"thread": true}', 'bad'])
def test_invalid_read_markers_rejected(client, workspace, markers):
    response = client.get('/v1/discover', params={'network': workspace['id'], 'read_at': markers},
                          headers={'X-Workspace-Token': workspace['token']})
    assert response.status_code == 400


def test_no_markers_does_not_query_database():
    from app.infrastructure.postgres.conversations import PostgresMessages, open_read_scope

    class NoQueries:
        def get_bind(self):
            raise AssertionError('No query needed')
    with open_read_scope(NoQueries(), '11111111-1111-4111-8111-111111111111'):
        assert PostgresMessages(None).room_activity({}, ME, 0, 100) == {}
