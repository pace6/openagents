"""PostgreSQL characterizations of the Files reads (#139 track B, push 1).

The read rule runs inside the query, before counting and paging, so a reader's
pages and totals hold only what it may read, on PostgreSQL as on SQLite. A
bot's list reaches through the Grok MCP door, as in test_files_characterization_bots.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import FileRecord
from app.services.access_model import create_grant
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401
from tests.files_helpers import add_file, event_types, outside_world, store  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_bot_files import _said, _setup_files
from tests.test_grokbot import _call, _grant, session_secret  # noqa: F401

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
