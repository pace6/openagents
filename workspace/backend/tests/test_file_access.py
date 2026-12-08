"""The Access facts the Files write operations consume."""

import pytest

from app.business.files import AgentReader, PersonReader, RightFact
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileAccess
from app.models import FileRecord, User, Workspace, WorkspaceMember, WorkspaceMembership
from app.services.access_model import create_grant


@pytest.fixture
def access_rows(db):
    workspace = Workspace(name="File Access facts")
    other = Workspace(name="Other Workspace")
    db.add_all([workspace, other])
    db.flush()
    readers = tuple(PersonReader(f"{name}@acme.test", role)
                    for name, role in (("mia", "member"), ("olga", "member"), ("vic", "viewer")))
    for reader in readers:
        user = User(email=reader.email)
        db.add(user)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=workspace.id, user_id=user.id, role=reader.role))
    rows = {}
    for key, visibility in (("secret", "private"), ("shared", "private"), ("public", "public")):
        rows[key] = FileRecord(id=key, workspace_id=workspace.id, filename=f"{key}.md", content_type="text/markdown",
                               size=3, storage_key=key, uploaded_by="human:mia@acme.test", owner="human:mia@acme.test",
                               visibility=visibility)
        db.add(rows[key])
    db.flush()
    for reader in readers[1:]:
        create_grant(db, workspace.id, resource_kind="file", resource_id="shared", grantee_kind="human",
                     grantee_id=reader.email, rights=["read"], granted_by=readers[0].email)
        create_grant(db, other.id, resource_kind="file", resource_id="secret", grantee_kind="human",
                     grantee_id=reader.email, rights=["read", "act"], granted_by=readers[0].email)
    db.commit()
    return workspace.id, readers, rows


def test_file_access_readable_distinguishes_owner_public_and_local_read_grants(db, access_rows):
    """FileAccess.readable permits a local grant, while the matching foreign grant is ineffective."""
    workspace, (owner, *others), rows = access_rows
    with open_read_scope(db, workspace):
        access = PostgresFileAccess()
        assert access.readable(owner, rows["secret"])
        for reader in others:
            assert [access.readable(reader, rows[key]) for key in ("secret", "shared", "public")] == [False, True, True]


def test_file_access_right_accepts_public_act_and_keeps_read_only_grants_read_only(db, access_rows):
    """FileAccess.right gives owners and public-file readers act, but a read grant gives read only."""
    workspace, (owner, *others), rows = access_rows
    with open_read_scope(db, workspace):
        access = PostgresFileAccess()
        assert access.right(owner, rows["secret"], "act") == RightFact(True, False)
        for reader in others:
            assert access.right(reader, rows["secret"], "act") == RightFact(False, False)
            assert access.right(reader, rows["shared"], "read") == RightFact(True, False)
            assert access.right(reader, rows["shared"], "act") == RightFact(False, False)
            assert access.right(reader, rows["public"], "act") == RightFact(True, False)
        writer = AgentReader("writer", owner.email)
        db.add(WorkspaceMember(workspace_id=workspace, agent_name="writer", owner_email=owner.email))
        db.flush()
        assert access.right(writer, rows["secret"], "read") == RightFact(True, True)
        assert access.right(writer, rows["public"], "read") == RightFact(True, False)


def test_file_access_bot_shared_counts_grants_to_the_selected_bot_in_the_workspace(db, access_rows):
    """FileAccess.bot_shared detects a live agent-use grant on this Workspace's agent."""
    workspace, (owner, teammate, _), _ = access_rows
    db.add_all([
        WorkspaceMember(workspace_id=workspace, agent_name=name, owner_email=owner.email)
        for name in ("writer", "other")
    ])
    db.flush()
    create_grant(db, workspace, resource_kind="agent", resource_id="other", grantee_kind="human",
                 grantee_id=teammate.email, rights=["act"], granted_by=owner.email)
    with open_read_scope(db, workspace):
        adapter = PostgresFileAccess()
        assert adapter.bot_shared("other") is True
        assert adapter.bot_shared("writer") is False
        create_grant(db, workspace, resource_kind="agent", resource_id="writer", grantee_kind="human",
                     grantee_id=teammate.email, rights=["act"], granted_by=owner.email)
        assert adapter.bot_shared("writer") is True


def test_file_access_manageable_does_not_treat_read_access_as_control(db, access_rows):
    """FileAccess.manageable refuses a private file's read-only grantee and a public-file reader."""
    workspace, (owner, *others), rows = access_rows
    with open_read_scope(db, workspace):
        access = PostgresFileAccess()
        assert access.manageable(owner, rows["secret"])
        for reader in others:
            assert [access.manageable(reader, rows[key]) for key in ("secret", "shared", "public")] == [False] * 3
