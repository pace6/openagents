"""PostgreSQL characterizations of the Files reads (#139 track B, push 1).

The read rule runs inside the query, before counting and paging, so a reader's
pages and totals hold only what it may read, on PostgreSQL as on SQLite. A
bot's list reaches through the Grok MCP door, as in test_files_characterization_bots.
"""

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from app.models import FileRecord, SecurityGroup, SecurityGroupMember, WorkspaceMember
from app.services import grokbot_agent
from app.services.access_model import create_grant
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.files_helpers import add_file, event_types, outside_world, store  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_bot_files import SOMEONE, _file, _said
from tests.test_grokbot import OWNER, _add_grok, _call, _grant, _route, _setup, _team_role, _trigger, session_secret  # noqa: F401


def _setup_files(client, ws, db, monkeypatch):
    """Grok, owned by a member, woken in the room, with Reports/q3.md (public),
    Reports/salary.md (the owner's private) and Reports/board.md (someone else's private).

    The wake goes through the real wake check: the replaced webhook reads the
    thread through the MCP door, which acknowledges the wake.
    """
    _add_grok(client, ws)
    member = db.execute(select(WorkspaceMember).where(WorkspaceMember.agent_name == "grok")).scalar_one()
    member.owner_email = OWNER
    db.commit()
    _team_role(db, ws, OWNER, "member")
    ids = {
        "q3": _file(db, ws, "Reports/q3.md", "Revenue up 12%."),
        "salary": _file(db, ws, "Reports/salary.md", "Band C pays 80k.", f"human:{OWNER}", "private"),
        "board": _file(db, ws, "Reports/board.md", "Raise in March.", SOMEONE, "private"),
        "keep": _file(db, ws, "Empty/.keep", "", SOMEONE, "public", "text/plain"),
    }
    key = _setup(client, ws)["connectionKey"]
    sent = []

    async def webhook_that_reads_the_thread(url, webhook_key, body):
        sent.append(body)
        read = await asyncio.to_thread(_call, client, key, "workspace_read_thread", {"reference": body["reference"]})
        assert read["isError"] is False, read

    monkeypatch.setattr(grokbot_agent, "_wake", webhook_that_reads_the_thread)
    asyncio.run(grokbot_agent.invoke_grokbot_agent(db, ws["id"], _trigger(db, ws), _route(db, "grok"), 0))
    (wake,) = sent
    return ids, wake["reference"], key

# Oldest first. Mia reads her own, the public ones and the one Ben grants her.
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


def _files(db, ws, store):
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    ids = {}
    for minute, (name, owner, visibility) in enumerate(LAYOUT):
        ids[name] = add_file(db, ws, store, name, owner, visibility)
        db.get(FileRecord, ids[name]).created_at = start + timedelta(minutes=minute)
    db.commit()
    create_grant(db, ws["id"], resource_kind="file", resource_id=ids["Reports/deep/q4.md"], grantee_kind="human",
                 grantee_id="mia@issue.test", rights=["read"], granted_by="ben@issue.test")
    db.commit()
    return ids


def test_a_readers_pages_and_total_hold_only_what_it_reads(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    ids = _files(db, workspace, store)
    url = f"/v1/files?network={workspace['id']}&limit=2"
    pages = [saved(client.get(f"{url}&offset={offset}", headers=mia)) for offset in (0, 2, 4)]
    assert [page["total"] for page in pages] == [5, 5, 5]
    assert [[f["id"] for f in page["files"]] for page in pages] == [
        [ids["notes.md"], ids["Reports/deep/.keep"]], [ids["Reports/deep/q4.md"], ids["Reports/q3.md"]],
        [ids["Reports/q1.md"]]]
    # Storage counts every record of the Workspace, and comes with the first page only.
    assert pages[0]["storage"]["active_bytes"] == 3 * len(LAYOUT)
    assert "storage" not in pages[1]
    everything = saved(client.get(f"/v1/files?network={workspace['id']}&limit=200", headers=machine(workspace)))
    assert everything["total"] == len(LAYOUT)


def test_a_trashed_file_is_listed_for_who_reads_it(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    ids = _files(db, workspace, store)
    for name in ("Reports/q3.md", "ben.md"):
        db.get(FileRecord, ids[name]).status = "deleted"
    db.commit()
    listed = saved(client.get(f"/v1/files?network={workspace['id']}&status=deleted", headers=mia))
    assert (listed["total"], [f["id"] for f in listed["files"]]) == (1, [ids["Reports/q3.md"]])
    trash = saved(client.get(f"/v1/files/trash?network={workspace['id']}", headers=mia))
    assert [entry["trash_id"] for entry in trash["entries"]] == [ids["Reports/q3.md"]]


def test_browse_counts_only_what_the_reader_reads(client, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia")
    ids = _files(db, workspace, store)
    top = saved(client.get(f"/v1/files/browse?network={workspace['id']}", headers=mia))
    assert [(f["path"], f["file_count"], f["folder_count"], f["total_count"]) for f in top["folders"]] == [
        ("Reports", 2, 1, 3)]
    assert ([f["id"] for f in top["files"]], top["total"]) == ([ids["notes.md"]], 1)
    reports = saved(client.get(f"/v1/files/browse?network={workspace['id']}&path=Reports&limit=1", headers=mia))
    assert [(f["path"], f["file_count"]) for f in reports["folders"]] == [("Reports/deep", 1)]
    assert ([f["id"] for f in reports["files"]], reports["total"]) == ([ids["Reports/q1.md"]], 2)


def test_a_bots_list_reaches_its_own_its_owners_and_the_public_files(client, workspace, db, monkeypatch, store):
    # Reports holds q3 (public), salary (the owner's private) and board (someone else's private).
    _, ref, key = _setup_files(client, workspace, db, monkeypatch)
    add_file(db, workspace, store, "Notes/grok.md", "openagents:grok", "private")

    def listed():
        return _said(_call(client, key, "workspace_list_files", {"reference": ref, "recursive": True}))

    seen = listed()
    assert all(f"- {name} ·" in seen for name in ("Notes/grok.md", "Reports/q3.md", "Reports/salary.md"))
    assert "Reports/board.md" not in seen
    # Once others may call it, the bot no longer reaches its owner's private files.
    _grant(db, workspace, "agent", "grok", "human", "teammate@pace6.tech")
    seen = listed()
    assert "- Notes/grok.md ·" in seen and "- Reports/q3.md ·" in seen
    assert "Reports/salary.md" not in seen and "Reports/board.md" not in seen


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


def test_a_bots_list_keeps_a_file_its_group_granted_when_it_leaves_the_group_mid_request(
        client, pg, workspace, db, monkeypatch, store):
    # Board is someone else's private file; the bot reads it only through its group.
    ids, ref, key = _setup_files(client, workspace, db, monkeypatch)
    group = SecurityGroup(workspace_id=workspace["id"], name="Readers", slug="readers", kind="custom")
    db.add(group)
    db.flush()
    db.add(SecurityGroupMember(group_id=group.id, principal_kind="agent", principal_id="grok"))
    create_grant(db, workspace["id"], resource_kind="file", resource_id=ids["board"], grantee_kind="group",
                 grantee_id=group.id, rights=["read"], granted_by="someone")
    db.commit()

    def listed():
        return _said(_call(client, key, "workspace_list_files", {"reference": ref, "recursive": True}))

    leave = text("DELETE FROM security_group_members WHERE principal_kind = 'agent' AND principal_id = 'grok'")
    with after_first(pg, files_query, leave) as fired:
        seen = listed()
    assert fired, "the list ran no query on files"
    # The bot leaves after the Files query; the exact checks still count the group it was in.
    assert "- Reports/board.md ·" in seen
    with Session(pg) as other:
        assert other.query(SecurityGroupMember).filter_by(group_id=group.id).count() == 0
    assert "Reports/board.md" not in listed()


def files_query(statement, parameters=None):
    return statement.lstrip().upper().startswith("SELECT") and "FROM files" in statement


def test_a_shared_bot_listing_a_folder_decides_its_sharing_before_the_folder_is_looked_up(
        client, pg, workspace, db, monkeypatch, store):
    # Reports holds q3 (public), salary (the owner's private) and board (someone else's private).
    _, ref, key = _setup_files(client, workspace, db, monkeypatch)
    _grant(db, workspace, "agent", "grok", "human", "teammate@pace6.tech")

    def listed():
        return _said(_call(client, key, "workspace_list_files", {"reference": ref, "folder": "reports"}))

    revoke = text("UPDATE resource_grants SET revoked_at = now() "
                  "WHERE resource_kind = 'agent' AND resource_id = 'grok' AND revoked_at IS NULL")
    # The bot's last sharing grant is revoked right after the folder's own query on files.
    with after_first(pg, files_query, revoke) as fired:
        seen = listed()
    assert fired, "the list ran no query on files"
    # The bot was shared when its call began, so it does not reach its owner's private file.
    assert "- Reports/q3.md ·" in seen and "Reports/salary.md" not in seen and "Reports/board.md" not in seen
    # Its next call begins unshared and reaches it.
    assert "- Reports/salary.md ·" in listed()


def _group_reads(db, workspace, email, *file_ids):
    group = SecurityGroup(workspace_id=workspace["id"], name="Readers", slug="readers", kind="custom")
    db.add(group)
    db.flush()
    db.add(SecurityGroupMember(group_id=group.id, principal_kind="human", principal_id=email))
    for file_id in file_ids:
        create_grant(db, workspace["id"], resource_kind="file", resource_id=file_id, grantee_kind="group",
                     grantee_id=group.id, rights=["read"], granted_by="mia@issue.test")
    db.commit()
    return group.id


def test_an_issue_checks_all_its_files_with_the_groups_its_reader_had_at_the_first(
        client, pg, db, workspace, store, sign_in):
    from app.models import Issue

    mia = sign_in(workspace, "mia")
    ben = sign_in(workspace, "ben")
    first = add_file(db, workspace, store, "a.md", "human:mia@issue.test", "private")
    second = add_file(db, workspace, store, "b.md", "human:mia@issue.test", "private")
    group = _group_reads(db, workspace, "ben@issue.test", first, second)
    leave = text("DELETE FROM security_group_members WHERE principal_id = 'ben@issue.test'")

    def first_checked(statement, parameters):
        # Neither selection orders its files: whichever is checked first fires it.
        return "FROM resource_grants" in statement and any(f in str(parameters) for f in (first, second))

    def rejoin():
        with pg.begin() as other:
            other.execute(text("INSERT INTO security_group_members (group_id, principal_kind, principal_id) "
                               "VALUES (:group, 'human', 'ben@issue.test')"), {"group": group})

    # Ben leaves the group right after his first file is checked. Both files stay readable to the
    # request, so it reaches the share refusal rather than "unavailable".
    url = f"/v1/issues?network={workspace['id']}"
    with after_first(pg, first_checked, leave) as fired:
        refused = client.post(url, headers=ben, json={"title": "Both", "file_ids": [first, second]})
    assert fired, "the first file's check ran no grant query"
    assert (refused.status_code, refused.json()["detail"]) == (403, "You cannot share this attachment with the issue")
    rejoin()

    # The discussion lists both attachments the same way.
    issue = saved(client.post(url, headers=mia, json={"title": "Read"}))
    db.get(Issue, issue["id"]).file_ids = [first, second]
    db.commit()
    with after_first(pg, first_checked, leave) as fired:
        read = saved(client.get(f"/v1/issues/{issue['id']}?network={workspace['id']}", headers=ben))
    assert fired, "the first attachment's check ran no grant query"
    assert sorted(a["file_id"] for a in read["attachments"]) == sorted([first, second])
    with Session(pg) as other:
        assert other.query(SecurityGroupMember).filter_by(group_id=group).count() == 0


def test_an_issue_checks_sharing_with_the_groups_its_reader_has_when_the_share_is_checked(
        client, pg, db, workspace, store, sign_in):
    ben = sign_in(workspace, "ben")
    fid = add_file(db, workspace, store, "plan.md", "human:mia@issue.test", "private")
    group = SecurityGroup(workspace_id=workspace["id"], name="Sharers", slug="sharers", kind="custom")
    db.add(group)
    db.flush()
    db.add(SecurityGroupMember(group_id=group.id, principal_kind="human", principal_id="ben@issue.test"))
    create_grant(db, workspace["id"], resource_kind="file", resource_id=fid, grantee_kind="group",
                 grantee_id=group.id, rights=["read", "share"], granted_by="mia@issue.test")
    db.commit()
    group_id = group.id
    leave = text("DELETE FROM security_group_members WHERE principal_id = 'ben@issue.test'")

    def read_checked(statement, parameters):
        return "FROM resource_grants" in statement and fid in str(parameters)

    # Ben leaves the group right after the file's read check. The read stands; the share check
    # that follows reads his groups again, without the one he left.
    url = f"/v1/issues?network={workspace['id']}"
    with after_first(pg, read_checked, leave) as fired:
        refused = client.post(url, headers=ben, json={"title": "Plan", "file_ids": [fid]})
    assert fired, "the file's read check ran no grant query"
    assert (refused.status_code, refused.json()["detail"]) == (403, "You cannot share this attachment with the issue")
    with Session(pg) as other:
        assert other.get(FileRecord, fid).visibility == "private"

    # Back in the group, the same request shares it.
    with pg.begin() as other:
        other.execute(text("INSERT INTO security_group_members (group_id, principal_kind, principal_id) "
                           "VALUES (:group, 'human', 'ben@issue.test')"), {"group": group_id})
    saved(client.post(url, headers=ben, json={"title": "Plan", "file_ids": [fid]}))
    with Session(pg) as other:
        assert other.get(FileRecord, fid).visibility == "public"


def test_info_poster_and_download_decide_on_the_record_their_first_file_query_found(
        client, pg, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ben = sign_in(workspace, "ben") | machine(workspace)
    fid = add_file(db, workspace, store, "Shared/plan.md", "human:mia@issue.test", "public", data=b"plan")

    def set_file(change):
        with pg.begin() as other:
            other.execute(text(f"UPDATE files SET {change} WHERE id = :id"), {"id": fid})

    def read_while(change, url, headers):
        """The answer to `url`; another connection commits `change` right after the request's first file query."""
        with after_first(pg, files_query, text(f"UPDATE files SET {change} WHERE id = '{fid}'")) as fired:
            answer = client.get(url, headers=headers)
        assert fired, f"{url} ran no query on files"
        return answer

    def committed():
        with Session(pg) as other:
            found = other.get(FileRecord, fid)
            return found.status, found.visibility

    # Made private after the record is found: Ben still reads the public record.
    info = read_while("visibility = 'private'", f"/v1/files/{fid}/info", ben)
    assert (info.status_code, info.json()["data"]["effective_visibility"]) == (200, "public")
    assert committed() == ("active", "private")
    set_file("visibility = 'public'")
    download = read_while("visibility = 'private'", f"/v1/files/{fid}", ben)
    assert (download.status_code, download.content) == (200, b"plan")
    assert committed() == ("active", "private")
    set_file("visibility = 'public'")

    # Trashed after the record is found: the info and the poster of the active record.
    info = read_while("status = 'deleted'", f"/v1/files/{fid}/info", mia)
    assert (info.status_code, info.json()["data"]["id"]) == (200, fid)
    assert committed() == ("deleted", "public")
    set_file("status = 'active'")
    poster = read_while("status = 'deleted'", f"/v1/files/{fid}/poster", mia)
    assert (poster.status_code, poster.json()["data"]) == (200, {"image": None})
    assert committed() == ("deleted", "public")
    set_file("status = 'active'")

    # Ben's refusal is decided on the private record found first, though it is made public meanwhile.
    set_file("visibility = 'private'")
    refused = read_while("visibility = 'public'", f"/v1/files/{fid}", ben)
    assert (refused.status_code, refused.json()["message"]) == (403, "No access to this file")
    assert committed() == ("active", "public")


@pytest.fixture
def http(integration_app):
    with_errors = TestClient(integration_app, raise_server_exceptions=False)
    try:
        yield with_errors
    finally:
        with_errors.close()


def test_a_purge_whose_commit_fails_leaves_the_records_without_their_content(http, pg, db, workspace, store, sign_in):
    mia = sign_in(workspace, "mia") | machine(workspace)
    ws = workspace["id"]
    made = saved(http.post("/v1/files", headers=mia, data={"network": ws},
                           files={"file": ("report.md", b"# Q3", "text/markdown")}))
    entry = saved(http.post("/v1/files/trash", headers=mia, json={"network": ws, "file_ids": [made["id"]]}))
    trash_id = entry["entries"][0]["trash_id"]
    with Session(pg) as other:
        before = other.get(FileRecord, made["id"])
        key, deleted_at, trash_path = before.storage_key, before.deleted_at, before.trash_path
    # The DELETE itself passes; PostgreSQL refuses the transaction at COMMIT.
    with pg.begin() as conn:
        conn.execute(text("CREATE FUNCTION refuse_commit() RETURNS trigger LANGUAGE plpgsql AS "
                          "'BEGIN RAISE EXCEPTION ''test database refused the commit''; END'"))
        conn.execute(text("CREATE CONSTRAINT TRIGGER refused_files_purge AFTER DELETE ON files "
                          "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION refuse_commit()"))
    try:
        failed = http.post("/v1/files/trash/purge", headers=mia, json={"network": ws, "trash_ids": [trash_id]})
    finally:
        with pg.begin() as conn:
            conn.execute(text("DROP TRIGGER refused_files_purge ON files"))
            conn.execute(text("DROP FUNCTION refuse_commit()"))
    assert failed.status_code == 500
    with Session(pg) as other:
        left = other.get(FileRecord, made["id"])
        assert (left.status, left.trash_id, left.trash_path, left.deleted_at, left.storage_key) == (
            "deleted", trash_id, trash_path, deleted_at, key)
    with pytest.raises(FileNotFoundError):
        store.read(key)
    assert event_types(db, workspace) == ["workspace.file.uploaded", "workspace.file.deleted"]
