"""Files and Issue attachment adapter cases against the real PostgreSQL schema."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.business.files import AgentReader, FileQuery, PersonReader
from app.business.issues import IssueAttachmentReader
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.files import PostgresFileAccess, PostgresFileRecords
from app.infrastructure.postgres.issue_discussion import PostgresIssueDiscussionAccess
from app.infrastructure.postgres.issues import PostgresIssueAttachments
from app.models import FileRecord, SecurityGroup, SecurityGroupMember, User, Workspace, WorkspaceMember, WorkspaceMembership
from app.services.access_model import create_grant, revoke_grant
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_bot_files import SOMEONE
from tests.test_grokbot import OWNER

@contextmanager
def after_first(engine, matches, change):
    """Commit `change` on another connection right after the first statement that `matches` accepts.

    PostgreSQL reads committed rows statement by statement, so whatever the
    request reads after that statement sees the change. Yields the statements it fired on.
    """
    fired = []

    def hook(conn, cursor, statement, parameters, context, executemany):
        if not fired and matches(statement, parameters):
            fired.append(statement)
            with engine.begin() as other:
                other.execute(change)

    event.listen(engine, "after_cursor_execute", hook)
    try:
        yield fired
    finally:
        event.remove(engine, "after_cursor_execute", hook)


def files_query(statement, parameters=None):
    return statement.lstrip().upper().startswith("SELECT") and "FROM files" in statement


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


def add_group(db, ws, kind, principal, file_ids, rights):
    group = SecurityGroup(workspace_id=ws, name="Readers", slug="readers", kind="custom")
    db.add(group)
    db.flush()
    db.add(SecurityGroupMember(group_id=group.id, principal_kind=kind, principal_id=principal))
    for id_ in file_ids:
        create_grant(db, ws, resource_kind="file", resource_id=id_, grantee_kind="group", grantee_id=group.id,
                     rights=rights, granted_by="mia@issue.test")
    db.commit()
    return group.id


def test_file_access_right_keeps_the_groups_held_for_the_bot_listing_query(db, pg, record_workspace):
    """FileAccess.right uses the bot's groups held when the candidates were read."""
    ws = record_workspace
    db.add(WorkspaceMember(workspace_id=ws, agent_name="grok", owner_email=OWNER))
    insert_file(db, ws, "board", "Reports/board.md", SOMEONE)
    group = add_group(db, ws, "agent", "grok", ["board"], ["read"])
    removal = text("DELETE FROM security_group_members WHERE principal_kind = 'agent' AND principal_id = 'grok'")
    access = PostgresFileAccess()
    records = PostgresFileRecords()
    bot = AgentReader("grok", OWNER)

    with Session(pg) as reader, open_read_scope(reader, ws):
        held = access.hold(bot)
        with after_first(pg, files_query, removal) as fired:
            (selected,) = records.bot_reach(held, "active", None, True)
        assert fired and selected.id == "board"
        assert access.right(held, selected, "read").allowed
    with Session(pg) as reader, open_read_scope(reader, ws):
        assert reader.query(SecurityGroupMember).filter_by(group_id=group).count() == 0
        assert not access.right(access.hold(bot), reader.get(FileRecord, "board"), "read").allowed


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


def test_issue_attachment_files_uses_one_held_reader_across_grant_queries(db, pg, record_workspace):
    """IssueAttachments.files keeps both readable facts for the reader's held groups."""
    ws = record_workspace
    for id_ in ("a", "b"):
        insert_file(db, ws, id_, f"{id_}.md", "human:mia@issue.test")
    add_group(db, ws, "human", "ben@issue.test", ["a", "b"], ["read"])
    removal = text("DELETE FROM security_group_members WHERE principal_id = 'ben@issue.test'")
    reader = IssueAttachmentReader("human", "ben@issue.test", "member")

    def grant_read(statement, parameters):
        return "FROM resource_grants" in statement and any(f"'{id_}'" in str(parameters) for id_ in ("a", "b"))

    with Session(pg) as session, open_read_scope(session, ws):
        attachments = PostgresIssueAttachments(PostgresFileRecords(), PostgresFileAccess())
        with after_first(pg, grant_read, removal) as fired:
            facts = attachments.files(["a", "b"], reader)
        assert fired and {(fact.file.id, fact.readable) for fact in facts} == {("a", True), ("b", True)}


def test_issue_attachment_share_rechecks_groups_after_an_earlier_read(db, pg, record_workspace):
    """IssueAttachments.may_share_file uses the current group membership after an earlier read."""
    ws = record_workspace
    insert_file(db, ws, "plan", "plan.md", "human:mia@issue.test")
    group = add_group(db, ws, "human", "ben@issue.test", ["plan"], ["read", "share"])
    removal = text("DELETE FROM security_group_members WHERE principal_id = 'ben@issue.test'")
    reader = IssueAttachmentReader("human", "ben@issue.test", "member")
    attachments = PostgresIssueAttachments(PostgresFileRecords(), PostgresFileAccess())

    with Session(pg) as session, open_read_scope(session, ws):
        with after_first(pg, lambda sql, args: "FROM resource_grants" in sql and "plan" in str(args), removal) as fired:
            (fact,) = attachments.files(["plan"], reader)
        assert fired and fact.readable
        assert not attachments.may_share_file(fact.file, reader)
    with pg.begin() as other:
        other.execute(text("INSERT INTO security_group_members (group_id, principal_kind, principal_id) "
                           "VALUES (:group, 'human', 'ben@issue.test')"), {"group": group})
    with Session(pg) as session, open_read_scope(session, ws):
        assert attachments.may_share_file(session.get(FileRecord, "plan"), reader)


def test_issue_discussion_file_facts_keeps_the_held_reader_after_group_withdrawal(db, pg, record_workspace):
    """IssueDiscussionAccess.file_facts uses one held reader for both files in the discussion."""
    ws = record_workspace
    ids = ["a", "b"]
    for file_id in ids:
        insert_file(db, ws, file_id, f"{file_id}.md", "human:mia@issue.test")
    add_group(db, ws, "human", "ben@issue.test", ids, ["read"])
    removal = text("DELETE FROM security_group_members WHERE principal_id = 'ben@issue.test'")
    reader = IssueAttachmentReader("human", "ben@issue.test", "member")
    access = PostgresIssueDiscussionAccess(PostgresFileAccess())

    def first_file_grant(statement, parameters):
        return "FROM resource_grants" in statement and any(f"'{file_id}'" in str(parameters) for file_id in ids)

    with Session(pg) as session, open_read_scope(session, ws):
        with after_first(pg, first_file_grant, removal) as fired:
            facts = access.file_facts(ids, reader)
        assert fired
        assert {file.file_id: readable for file, readable in facts} == {"a": True, "b": True}


def test_file_by_id_keeps_visibility_and_status_from_the_first_statement(db, pg, record_workspace):
    """Files.by_id returns the found file, even when a competing statement commits changes."""
    ws = record_workspace
    insert_file(db, ws, "plan", "Shared/plan.md", "human:mia@issue.test", "public")
    db.commit()
    change = text("UPDATE files SET status = 'deleted', visibility = 'private' WHERE id = 'plan'")

    with Session(pg) as reader, open_read_scope(reader, None):
        with after_first(pg, files_query, change) as fired:
            row = PostgresFileRecords().by_id("plan")
        assert fired and (row.status, row.visibility) == ("active", "public")
    with Session(pg) as observer:
        row = observer.get(FileRecord, "plan")
        assert (row.status, row.visibility) == ("deleted", "private")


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
