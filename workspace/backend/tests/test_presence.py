from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import access
from app.infrastructure.postgres.access_identity import verify_workspace_access
from app.models import User, Workspace, WorkspaceMembership
from app.services import presence


@pytest.fixture(autouse=True)
def fresh():
    presence.forget()
    yield
    presence.forget()


@pytest.mark.postgres
def test_workspace_access_notes_only_the_signed_person_once_per_minute(db, monkeypatch):
    """WorkspaceCredentialFacts.signed_role notes presence in a separate session with PostgreSQL SET LOCAL."""
    workspace = Workspace(name="Presence", slug="presence", password_hash="workspace-token")
    mia = User(email="mia@acme.test")
    adam = User(email="adam@acme.test")
    db.add_all([workspace, mia, adam])
    db.flush()
    workspace_id, mia_id, adam_id = workspace.id, mia.id, adam.id
    db.add_all([
        WorkspaceMembership(workspace_id=workspace_id, user_id=mia_id, role="member"),
        WorkspaceMembership(workspace_id=workspace_id, user_id=adam_id, role="member"),
    ])
    db.commit()
    monkeypatch.setattr(access, "verify_identity_claims", lambda _: {"email": mia.email})

    def last_seen():
        db.expire_all()
        return dict(db.execute(
            select(WorkspaceMembership.user_id, WorkspaceMembership.last_seen_at)
            .where(WorkspaceMembership.workspace_id == workspace_id)
        ).all())

    assert verify_workspace_access(workspace, "workspace-token", None, db=db, min_role="member")
    assert last_seen() == {mia_id: None, adam_id: None}

    earliest_online = datetime.now(timezone.utc) - timedelta(seconds=120)
    assert verify_workspace_access(workspace, None, "Bearer person", db=db, min_role="member")
    seen = last_seen()
    assert seen[mia_id] is not None and seen[mia_id] >= earliest_online
    assert seen[adam_id] is None

    old = datetime.now(timezone.utc) - timedelta(minutes=5)
    membership = db.scalar(select(WorkspaceMembership).where(
        WorkspaceMembership.workspace_id == workspace_id, WorkspaceMembership.user_id == mia_id,
    ))
    membership.last_seen_at = old
    db.commit()
    assert verify_workspace_access(workspace, None, "Bearer person", db=db, min_role="member")
    assert last_seen()[mia_id] == old
