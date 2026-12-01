"""Who of a workspace's people is online (app/services/presence.py)."""
from datetime import datetime, timedelta, timezone

import pytest

from app.models import User, WorkspaceMembership
from app.services import presence
from tests.test_visibility import _bearer, people, no_push  # noqa: F401


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(presence, "ON_SQLITE", True)
    presence.forget()
    yield
    presence.forget()


def team(client, ws, user):
    r = client.get(f"/v1/workspaces/{ws['id']}/team", headers=_bearer(user, ws))
    assert r.status_code == 200, r.text
    return {row["email"]: row for row in r.json()["data"]}


def test_a_person_using_the_workspace_is_online(client, workspace, people):
    rows = team(client, workspace, "mia")
    assert rows["mia@acme.test"]["online"] is True
    assert rows["mia@acme.test"]["lastSeenAt"]
    # Nobody else has used it.
    assert rows["adam@acme.test"]["online"] is False
    assert rows["adam@acme.test"]["lastSeenAt"] is None


def test_seen_is_noted_at_most_once_a_minute(client, workspace, people, db):
    team(client, workspace, "mia")
    user = db.query(User).filter_by(email="mia@acme.test").one()
    member = db.query(WorkspaceMembership).filter_by(workspace_id=workspace["id"], user_id=user.id).one()
    old = datetime.now(timezone.utc) - timedelta(minutes=5)
    member.last_seen_at = old
    db.commit()
    team(client, workspace, "mia")  # within the minute: not written again
    db.expire_all()
    assert db.query(WorkspaceMembership).filter_by(workspace_id=workspace["id"], user_id=user.id).one().last_seen_at.replace(tzinfo=timezone.utc) == old


def test_online_is_two_minutes():
    now = datetime.now(timezone.utc)
    assert presence.online(now - timedelta(seconds=119), now)
    assert not presence.online(now - timedelta(seconds=121), now)
    assert not presence.online(None, now)
    assert presence.online((now - timedelta(seconds=30)).replace(tzinfo=None), now)


def test_a_machine_token_is_nobody(client, workspace, people):
    r = client.get(f"/v1/workspaces/{workspace['id']}/team", headers={"X-Workspace-Token": workspace["token"]})
    assert r.status_code == 200, r.text
    assert not any(row["online"] for row in r.json()["data"])
