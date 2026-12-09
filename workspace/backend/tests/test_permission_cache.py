"""Cached visibility/role results always reflect committed permission changes."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text, update
from sqlalchemy.orm import Session

from app import cache
from app.models import Channel, ChannelHumanMember, EventRecord, Workspace, WorkspaceMember, WorkspaceMembership
from app.infrastructure.postgres import access_resources
from app.infrastructure.postgres.access_identity import resolve_user_role
from app.business.access import Principal
from app.infrastructure.postgres.access_resources import hidden_channel_names
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.test_people_messaging import people, quiet_side_effects, _as  # noqa: F401


@pytest.fixture
def memory_cache(monkeypatch):
    store = {}
    monkeypatch.setattr(cache, 'get_bytes', lambda key: store.get(key))
    monkeypatch.setattr(cache, 'set_bytes', lambda key, value, ttl: store.__setitem__(key, value))
    monkeypatch.setattr(cache, 'delete_key', lambda key: store.pop(key, None))
    monkeypatch.setattr(cache, '_lazy_client', lambda: None)
    return store


@pytest.fixture
def computed(monkeypatch):
    """Counts real (uncached) hidden-thread computations."""
    calls = SimpleNamespace(n=0)
    real = access_resources._hidden_channel_names

    def counting(*args, **kwargs):
        calls.n += 1
        return real(*args, **kwargs)
    monkeypatch.setattr(access_resources, '_hidden_channel_names', counting)
    return calls


@pytest.fixture
def cache_workspace(db):
    """Seed a workspace without reaching the create route."""
    space = Workspace(name="Cache test", slug="cache-test")
    db.add(space)
    db.commit()
    return {"id": space.id}


@pytest.fixture
def private_room(db, cache_workspace):
    """Create the private room used by the visibility adapter."""
    room = Channel(workspace_id=cache_workspace["id"], name="mia-private",
                   visibility="private", owner_email="mia@acme.test")
    db.add(room)
    db.commit()
    return room


@pytest.fixture
def private(db, workspace):
    db.add(Channel(workspace_id=workspace['id'], name='mia-private', visibility='private', owner_email='mia@acme.test'))
    db.commit()
    db.add(EventRecord(id=str(uuid4()), network_id=workspace['id'], source='human:mia@acme.test',
                       target='channel/mia-private', timestamp=100, type='workspace.message.posted',
                       visibility='channel', payload={'content': 'secret'}))
    db.add(EventRecord(id=str(uuid4()), network_id=workspace['id'], source='human:adam@acme.test',
                       target='channel/general', timestamp=200, type='workspace.message.posted',
                       visibility='channel', payload={'content': 'public'}))
    db.commit()
    return db.query(Channel).filter_by(workspace_id=workspace['id'], name='mia-private').one()


def poll(client, workspace, who):
    response = client.get('/v1/events', params={'network': workspace['id']}, headers=_as(who, workspace))
    assert response.status_code == 200
    return [e['payload']['content'] for e in response.json()['data']['events']]


def adam(workspace):
    return Principal('human', email='adam@acme.test', role='admin', workspace_id=workspace['id'])


def test_hidden_threads_are_computed_once_until_permissions_change(
        client, db, workspace, people, memory_cache, computed, private):
    assert poll(client, workspace, 'adam') == ['public']
    first = computed.n
    for _ in range(3):
        assert poll(client, workspace, 'adam') == ['public']
    assert computed.n == first, 'served from the permission cache'


def committed_hidden_rooms(db, workspace):
    """Read the committed projection in the next caller's session."""
    with Session(db.get_bind()) as observer:
        return hidden_channel_names(observer, workspace["id"], adam(workspace))


def test_hidden_channel_names_tracks_committed_joins_and_leaves(db, cache_workspace, memory_cache, private_room):
    """access_resources.hidden_channel_names invalidates on a membership insert or delete."""
    assert committed_hidden_rooms(db, cache_workspace) == {"mia-private"}
    member = ChannelHumanMember(channel_id=private_room.id, user_email="adam@acme.test")
    db.add(member)
    db.commit()
    assert committed_hidden_rooms(db, cache_workspace) == set()
    db.delete(member)
    db.commit()
    assert committed_hidden_rooms(db, cache_workspace) == {"mia-private"}


def test_hidden_channel_names_tracks_committed_privacy_changes(db, cache_workspace, memory_cache, private_room):
    """access_resources.hidden_channel_names invalidates on a changed visibility field."""
    assert committed_hidden_rooms(db, cache_workspace) == {"mia-private"}
    private_room.visibility = "public"
    db.commit()
    assert committed_hidden_rooms(db, cache_workspace) == set()
    private_room.visibility = "private"
    db.commit()
    assert committed_hidden_rooms(db, cache_workspace) == {"mia-private"}


def test_bulk_visibility_update_and_raw_sql_writes_invalidate(db, cache_workspace, memory_cache, private_room):
    """permission_cache.cached observes the ORM and raw SQL bulk write listeners."""
    assert hidden_channel_names(db, cache_workspace['id'], adam(cache_workspace)) == {'mia-private'}
    db.execute(update(Channel).where(Channel.id == private_room.id).values(visibility='public'))
    db.commit()
    assert hidden_channel_names(db, cache_workspace['id'], adam(cache_workspace)) == set()
    db.execute(text("UPDATE channels SET visibility = 'private' WHERE name = 'mia-private'"))
    db.commit()
    assert hidden_channel_names(db, cache_workspace['id'], adam(cache_workspace)) == {'mia-private'}


def test_presence_and_activity_writes_keep_the_cache(db, cache_workspace, memory_cache, computed, private_room):
    """permission_cache.cached keeps entries across presence and room-activity writes."""
    member = WorkspaceMember(workspace_id=cache_workspace["id"], agent_name="on-duty", status="online")
    db.add(member)
    db.commit()
    hidden_channel_names(db, cache_workspace['id'], adam(cache_workspace))
    first = computed.n
    member.status = 'offline'
    db.commit()
    member.status = 'online'
    db.commit()
    db.execute(update(Channel).where(Channel.id == private_room.id).values(last_event_at=999))
    db.commit()
    hidden_channel_names(db, cache_workspace['id'], adam(cache_workspace))
    assert computed.n == first


def test_uncommitted_writes_bypass_the_cache(db, cache_workspace, memory_cache, private_room):
    """permission_cache.cached bypasses a pending membership and forgets it on rollback."""
    assert hidden_channel_names(db, cache_workspace['id'], adam(cache_workspace)) == {'mia-private'}
    db.add(ChannelHumanMember(channel_id=private_room.id, user_email='adam@acme.test'))
    db.flush()
    assert hidden_channel_names(db, cache_workspace['id'], adam(cache_workspace)) == set()
    db.rollback()
    assert hidden_channel_names(db, cache_workspace['id'], adam(cache_workspace)) == {'mia-private'}


def test_lost_generation_never_serves_an_old_answer(db, cache_workspace, memory_cache, private_room):
    """permission_cache.cached refreshes data when its generation key is lost."""
    assert hidden_channel_names(db, cache_workspace['id'], adam(cache_workspace)) == {'mia-private'}
    db.add(ChannelHumanMember(channel_id=private_room.id, user_email='adam@acme.test'))
    db.commit()
    for key in [k for k in memory_cache if k.startswith('perm-generation:')]:
        del memory_cache[key]
    assert hidden_channel_names(db, cache_workspace['id'], adam(cache_workspace)) == set()


def test_role_changes_take_effect_immediately(db, cache_workspace, sign_in, memory_cache):
    """access_identity.resolve_user_role observes role changes and removals on commit."""
    headers = sign_in(cache_workspace, "mia", "member")
    bearer = headers["Authorization"]
    space = db.get(Workspace, cache_workspace["id"])
    assert resolve_user_role(db, space, bearer) == "member"
    membership = db.query(WorkspaceMembership).filter_by(workspace_id=space.id).one()
    membership.role = "admin"
    db.commit()
    assert resolve_user_role(db, space, bearer) == "admin"
    db.delete(membership)
    db.commit()
    assert resolve_user_role(db, space, bearer) is None
