"""Reply citations and recalls stay within the authenticated conversation."""
from app.models import Channel, ChannelHumanMember
from tests.test_routing_choice import thread, two_members, no_push, post  # noqa: F401
from tests.test_issues import _bearer


def send(client, ws, target, content='reply', reply_to=None, user='ann', metadata=None):
    return client.post('/v1/events', headers=_bearer(user), json={
        'network': ws['id'], 'type': 'workspace.message.posted', 'source': 'human:spoof',
        'target': target, 'payload': {'content': content, 'sender_name': user.title(),
            **({'reply_to': reply_to} if reply_to else {})}, 'metadata': metadata or {},
    })


def test_reply_uses_stored_excerpt_not_forged_snapshot(client, workspace, thread):
    original = send(client, workspace, f'channel/{thread.name}', 'Original words').json()['data']
    response = send(client, workspace, original['target'], reply_to=original['id'], user='ben',
        metadata={'reply_to': {'content': 'forged quote'}})
    assert response.status_code == 200, response.text
    quoted = response.json()['data']['metadata']['reply_to']
    assert quoted['message_id'] == original['id']
    assert quoted['sender_name'] == 'Ann'
    assert quoted['content'] == 'Original words'
    assert quoted['thread_id'] == thread.id


def test_reply_cannot_copy_from_another_private_thread(client, workspace, thread, db):
    original = post(client, workspace, thread)
    other = Channel(workspace_id=workspace['id'], name='other', status='active', visibility='private')
    db.add(other); db.flush()
    db.add(ChannelHumanMember(channel_id=other.id, user_email='ben@acme.test')); db.commit()
    response = send(client, workspace, 'channel/other', reply_to=original['id'], user='ben')
    assert response.status_code >= 400, response.text


def test_dm_reply_allows_reverse_direction_but_not_another_pair(client, workspace, thread):
    original = send(client, workspace, 'human:ben@acme.test', 'A direct message').json()['data']
    reply = send(client, workspace, 'human:ann@acme.test', reply_to=original['id'], user='ben')
    assert reply.status_code == 200, reply.text
    assert reply.json()['data']['metadata']['reply_to']['thread_id'] == 'dm:human:ann@acme.test,human:ben@acme.test'
    denied = send(client, workspace, 'human:someone@acme.test', reply_to=original['id'])
    assert denied.status_code >= 400


def test_recall_control_events_cannot_be_forged(client, workspace, thread):
    response = client.post('/v1/events', headers=_bearer('ann'), json={
        'network': workspace['id'], 'type': 'workspace.message.recalled', 'source': 'human:ann@acme.test',
        'target': f'channel/{thread.name}', 'payload': {'recalled_message_id': 'someone-elses-message'},
    })
    assert response.status_code == 403
