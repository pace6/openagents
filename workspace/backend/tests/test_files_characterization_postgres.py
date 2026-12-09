"""Files and Issue attachment adapter cases against the real PostgreSQL schema."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.business.files import AgentReader, FileQuery, PersonReader
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileAccess, PostgresFileRecords
from app.models import FileRecord, User, Workspace, WorkspaceMember, WorkspaceMembership
from app.services.access_model import create_grant, revoke_grant
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_bot_files import SOMEONE
from tests.test_grokbot import OWNER

LAYOUT = (
    ("Reports/q1.md", "human:mia@issue.test", "public"),
    ("Reports/q2.md", "human:ben@issue.test", "private"),
    ("Reports/q3.md", "human:mia@issue.test", "private"),
    ("Reports/deep/q4.md", "human:ben@issue.test", "private"),
    ("Reports/deep/.keep", "human:ben@issue.test", "public"),
    ("notes.md", "human:ben@issue.test", "public"),
    ("ben.md", "human:ben@issue.test", "private"),
    ("bot.md", "openagents:agent-alpha", "private"),
)


@pytest.fixture
def record_workspace(db):
    workspace = Workspace(name="Files facts")
    db.add(workspace)
    db.flush()
    for email in ("mia@issue.test", "ben@issue.test", OWNER):
        person = User(email=email)
        db.add(person)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=workspace.id, user_id=person.id, role="member"))
    db.commit()
    return workspace.id


def insert_file(db, ws, id_, name, owner, visibility="private", **fields):
    file = FileRecord(id=id_, workspace_id=ws, filename=name, storage_key=id_, uploaded_by=owner, owner=owner,
                      content_type="text/markdown", size=4, visibility=visibility, **fields)
    db.add(file)
    return file


def test_bot_shared_observes_grant_and_withdrawal(db, pg, record_workspace):
    """FileAccess.bot_shared follows the current act grant for a private agent."""
    ws = record_workspace
    db.add(WorkspaceMember(workspace_id=ws, agent_name="grok", owner_email=OWNER, visibility="personal"))
    db.commit()
    access = PostgresFileAccess()

    def shared():
        with Session(pg) as reader, open_read_scope(reader, ws):
            return access.bot_shared("grok")

    assert shared() is False
    grant, _ = create_grant(db, ws, resource_kind="agent", resource_id="grok", grantee_kind="human",
                            grantee_id="ben@issue.test", rights=["read", "act"], granted_by=OWNER)
    db.commit()
    assert shared() is True
    revoke_grant(db, grant, OWNER)
    db.commit()
    assert shared() is False


def test_file_remove_rolls_back_when_a_deferred_trigger_refuses_commit(db, pg, record_workspace):
    """Files.remove stages deletion so a failed PostgreSQL commit preserves the entire row."""
    ws = record_workspace
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    insert_file(db, ws, "plan", "report.md", "human:mia@issue.test", status="deleted",
                deleted_at=now, trash_path="report.md", trash_id="entry")
    db.commit()
    with pg.begin() as conn:
        conn.execute(text("CREATE FUNCTION refuse_commit() RETURNS trigger LANGUAGE plpgsql AS "
                          "'BEGIN RAISE EXCEPTION ''test database refused the commit''; END'"))
        conn.execute(text("CREATE CONSTRAINT TRIGGER refused_files_purge AFTER DELETE ON files "
                          "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION refuse_commit()"))
    try:
        with Session(pg) as remover, open_read_scope(remover, ws):
            PostgresFileRecords().remove(remover.get(FileRecord, "plan"))
            remover.flush()
            with pytest.raises(DBAPIError, match="test database refused the commit"):
                remover.commit()
            remover.rollback()
    finally:
        with pg.begin() as conn:
            conn.execute(text("DROP TRIGGER refused_files_purge ON files"))
            conn.execute(text("DROP FUNCTION refuse_commit()"))
    with Session(pg) as observer:
        found = observer.get(FileRecord, "plan")
        assert (found.status, found.trash_id, found.trash_path, found.deleted_at, found.storage_key) == (
            "deleted", "entry", "report.md", now, "plan",
        )


@pytest.fixture
def layout(db, record_workspace):
    ws = record_workspace
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    for index, (name, owner, visibility) in enumerate(LAYOUT):
        insert_file(db, ws, name, name, owner, visibility, created_at=start + timedelta(minutes=index))
    db.flush()
    create_grant(db, ws, resource_kind="file", resource_id="Reports/deep/q4.md", grantee_kind="human",
                 grantee_id="mia@issue.test", rights=["read"], granted_by="ben@issue.test")
    db.commit()
    return ws


def test_files_page_counts_only_the_readable_trashed_rows(db, layout):
    """Files.page filters access before calculating the total for the deleted-status page."""
    for name in ("Reports/q3.md", "ben.md"):
        db.get(FileRecord, name).status = "deleted"
    db.flush()
    with open_read_scope(db, layout):
        rows, total = PostgresFileRecords().page(PersonReader("mia@issue.test", "member"), FileQuery(status="deleted"))
        assert (total, [row.id for row in rows]) == (1, ["Reports/q3.md"])


def test_files_under_returns_the_granted_deep_file_and_omits_hidden_files(db, layout):
    """Files.under gives browse only its readable candidate rows, with or without a folder."""
    with open_read_scope(db, layout):
        reader, records = PersonReader("mia@issue.test", "member"), PostgresFileRecords()
        expected = {"Reports/q1.md", "Reports/q3.md", "Reports/deep/q4.md", "Reports/deep/.keep"}
        assert {row.id for row in records.under(reader, None)} == expected | {"notes.md"}
        assert {row.id for row in records.under(reader, "Reports")} == expected


def test_files_bot_reach_includes_own_owner_and_public_but_not_an_unrelated_private_record(db, record_workspace):
    """Files.bot_reach supplies the public, own and owner's candidate rows for the access check."""
    ws = record_workspace
    db.add(WorkspaceMember(workspace_id=ws, agent_name="grok", owner_email=OWNER))
    for id_, name, owner, visibility in (
        ("own", "Notes/grok.md", "openagents:grok", "private"), ("q3", "Reports/q3.md", SOMEONE, "public"),
        ("salary", "Reports/salary.md", f"human:{OWNER}", "private"), ("board", "Reports/board.md", SOMEONE, "private"),
    ):
        insert_file(db, ws, id_, name, owner, visibility)
    db.flush()
    with open_read_scope(db, ws):
        bot = PostgresFileAccess().hold(AgentReader("grok", OWNER))
        candidates = PostgresFileRecords().bot_reach(bot, "active", None, True)
        assert [file.filename for file in candidates] == ["Notes/grok.md", "Reports/q3.md", "Reports/salary.md"]
