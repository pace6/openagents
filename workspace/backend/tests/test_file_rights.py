# -*- coding: utf-8 -*-
"""
Pixel Team #71: the web's Files routes that change records check the caller's
rights on each record, as DELETE /v1/files/{id} and the bots' tools do.

- A file the caller may not read answers as if it were not there.
- A file the caller may read but not act on (a read-only grant) is refused.
- A folder, or a trash entry, changes whole or not at all: one record in it
  the caller may not act on refuses the request and nothing changes.
- Public files work for every member and viewer, as before.

People: mia and olga are members, vic a viewer (tests/test_visibility.py).
"""

import uuid

import pytest

from app.models import FileRecord, User, WorkspaceMembership
from app.services.access_model import create_grant
from tests.test_visibility import _bearer, _claims, people, no_push  # noqa: F401


@pytest.fixture
def team(db, workspace, people):
    """`people` plus olga, a second member."""
    user = User(email="olga@acme.test", display_name="Olga")
    db.add(user)
    db.flush()
    db.add(WorkspaceMembership(workspace_id=workspace["id"], user_id=user.id, role="member"))
    db.commit()
    people["olga"] = _claims("olga@acme.test", "Olga")
    return workspace


def _add(db, ws, filename, owner, visibility, content_type="text/plain"):
    fid = str(uuid.uuid4())
    db.add(FileRecord(
        id=fid, workspace_id=ws["id"], filename=filename, content_type=content_type, size=3,
        storage_key=f"{ws['id']}/{fid}/{filename.rsplit('/', 1)[-1]}",
        uploaded_by=f"human:{owner}@acme.test", owner=f"human:{owner}@acme.test",
        visibility=visibility, status="active",
    ))
    db.commit()
    return fid


def _status(db, fid):
    db.expire_all()
    return db.get(FileRecord, fid).status


def _filename(db, fid):
    db.expire_all()
    return db.get(FileRecord, fid).filename


def _read_only(db, ws, fid, user):
    create_grant(db, ws["id"], resource_kind="file", resource_id=fid, grantee_kind="human",
                 grantee_id=f"{user}@acme.test", rights=["read"], granted_by="mia@acme.test")
    db.commit()


def _trash(client, ws, user, **body):
    return client.post("/v1/files/trash", headers=_bearer(user, ws), json={"network": ws["id"], **body})


def _restore(client, ws, user, **body):
    return client.post("/v1/files/trash/restore", headers=_bearer(user, ws), json={"network": ws["id"], **body})


def _purge(client, ws, user, **body):
    return client.post("/v1/files/trash/purge", headers=_bearer(user, ws), json={"network": ws["id"], **body})


def _rename(client, ws, user, path, new_path):
    return client.patch("/v1/files/folders", headers=_bearer(user, ws),
                        json={"network": ws["id"], "path": path, "new_path": new_path})


def _delete_folder(client, ws, user, path):
    return client.delete(f"/v1/files/folders?network={ws['id']}&path={path}", headers=_bearer(user, ws))


def _trash_id(client, ws, user, fid=None, path=None):
    r = _trash(client, ws, user, **({"file_ids": [fid]} if fid else {"paths": [path]}))
    assert r.status_code == 200, r.text
    return r.json()["data"]["entries"][0]["trash_id"]


# ---------------------------------------------------------------------------
# POST /v1/files/trash
# ---------------------------------------------------------------------------

class TestMoveToTrash:

    def test_owner_trashes_her_private_file(self, client, db, team):
        fid = _add(db, team, "notes/secret.txt", "mia", "private")
        r = _trash(client, team, "mia", file_ids=[fid])
        assert r.status_code == 200, r.text
        assert _status(db, fid) == "deleted"

    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_another_private_file_is_not_there(self, client, db, team, user):
        fid = _add(db, team, "notes/secret.txt", "mia", "private")
        r = _trash(client, team, user, file_ids=[fid])
        assert r.status_code == 200, r.text
        assert r.json()["data"]["not_found"] == [fid]
        assert r.json()["data"]["entries"] == []
        assert _status(db, fid) == "active"

    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_read_only_file_is_refused(self, client, db, team, user):
        fid = _add(db, team, "notes/secret.txt", "mia", "private")
        _read_only(db, team, fid, user)
        assert _trash(client, team, user, file_ids=[fid]).status_code == 403
        assert _status(db, fid) == "active"

    def test_folder_with_one_foreign_private_file_is_refused_whole(self, client, db, team):
        mine = _add(db, team, "docs/mine.txt", "olga", "public")
        hers = _add(db, team, "docs/hers.txt", "mia", "private")
        loose = _add(db, team, "loose.txt", "olga", "private")
        r = _trash(client, team, "olga", file_ids=[loose], paths=["docs"])
        assert r.status_code == 403, r.text
        assert "1 of the files" in r.json()["message"]
        assert [_status(db, f) for f in (mine, hers, loose)] == ["active"] * 3

    def test_folder_of_only_unseen_files_is_not_there(self, client, db, team):
        hers = _add(db, team, "private-docs/hers.txt", "mia", "private")
        r = _trash(client, team, "olga", paths=["private-docs"])
        assert r.status_code == 200, r.text
        assert r.json()["data"]["not_found"] == ["private-docs"]
        assert _status(db, hers) == "active"

    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_public_files_and_folders_as_before(self, client, db, team, user):
        one = _add(db, team, "pub/one.txt", "mia", "public")
        two = _add(db, team, "top.txt", "mia", "public")
        r = _trash(client, team, user, file_ids=[two], paths=["pub"])
        assert r.status_code == 200, r.text
        assert [_status(db, f) for f in (one, two)] == ["deleted", "deleted"]

    def test_a_private_keep_does_not_lock_the_folder(self, client, db, team):
        keep = _add(db, team, "shared/.keep", "mia", "private")
        pub = _add(db, team, "shared/pub.txt", "mia", "public")
        assert _trash(client, team, "olga", paths=["shared"]).status_code == 200
        assert [_status(db, f) for f in (keep, pub)] == ["deleted", "deleted"]


# ---------------------------------------------------------------------------
# POST /v1/files/trash/restore and /purge
# ---------------------------------------------------------------------------

class TestRestoreAndPurge:

    @pytest.mark.parametrize("route", [_restore, _purge])
    def test_owner_restores_or_purges_her_private_entry(self, client, db, team, route):
        fid = _add(db, team, "secret.txt", "mia", "private")
        tid = _trash_id(client, team, "mia", fid)
        r = route(client, team, "mia", trash_ids=[tid])
        assert r.status_code == 200, r.text
        db.expire_all()
        record = db.get(FileRecord, fid)
        assert (record.status if record else None) == ("active" if route is _restore else None)

    @pytest.mark.parametrize("route", [_restore, _purge])
    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_another_private_entry_is_not_there(self, client, db, team, route, user):
        fid = _add(db, team, "secret.txt", "mia", "private")
        tid = _trash_id(client, team, "mia", fid)
        r = route(client, team, user, trash_ids=[tid])
        assert r.status_code == 200, r.text
        assert r.json()["data"]["not_found"] == [tid]
        assert _status(db, fid) == "deleted"

    @pytest.mark.parametrize("route", [_restore, _purge])
    def test_all_leaves_unseen_entries_alone(self, client, db, team, route):
        hers = _add(db, team, "secret.txt", "mia", "private")
        mine = _add(db, team, "mine.txt", "olga", "private")
        _trash_id(client, team, "mia", hers)
        _trash_id(client, team, "olga", mine)
        r = route(client, team, "olga", all=True)
        assert r.status_code == 200, r.text
        assert _status(db, hers) == "deleted"
        db.expire_all()
        record = db.get(FileRecord, mine)
        assert (record.status if record else None) == ("active" if route is _restore else None)

    @pytest.mark.parametrize("route", [_restore, _purge])
    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_read_only_entry_is_refused(self, client, db, team, route, user):
        fid = _add(db, team, "secret.txt", "mia", "private")
        _read_only(db, team, fid, user)
        tid = _trash_id(client, team, "mia", fid)
        assert route(client, team, user, trash_ids=[tid]).status_code == 403
        assert _status(db, fid) == "deleted"

    @pytest.mark.parametrize("route", [_restore, _purge])
    def test_folder_entry_with_one_foreign_private_file_is_refused_whole(self, client, db, team, route):
        mine = _add(db, team, "docs/mine.txt", "olga", "public")
        hers = _add(db, team, "docs/hers.txt", "mia", "private")
        tid = _trash_id(client, team, "mia", path="docs")   # mia may act on both
        r = route(client, team, "olga", trash_ids=[tid])
        assert r.status_code == 403, r.text
        assert [_status(db, f) for f in (mine, hers)] == ["deleted", "deleted"]

    @pytest.mark.parametrize("route", [_restore, _purge])
    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_public_entries_as_before(self, client, db, team, route, user):
        fid = _add(db, team, "pub.txt", "mia", "public")
        tid = _trash_id(client, team, "mia", fid)
        assert route(client, team, user, trash_ids=[tid]).status_code == 200
        db.expire_all()
        record = db.get(FileRecord, fid)
        assert (record.status if record else None) == ("active" if route is _restore else None)


# ---------------------------------------------------------------------------
# PATCH and DELETE /v1/files/folders
# ---------------------------------------------------------------------------

class TestFolders:

    def test_owner_renames_and_deletes_her_folder(self, client, db, team):
        fid = _add(db, team, "mine/secret.txt", "mia", "private")
        assert _rename(client, team, "mia", "mine", "ours").status_code == 200
        assert _filename(db, fid) == "ours/secret.txt"
        assert _delete_folder(client, team, "mia", "ours").status_code == 200
        assert _status(db, fid) == "deleted"

    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_folder_of_only_unseen_files_is_not_there(self, client, db, team, user):
        fid = _add(db, team, "mine/secret.txt", "mia", "private")
        assert _rename(client, team, user, "mine", "taken").status_code == 404
        assert _delete_folder(client, team, user, "mine").status_code == 404
        assert _filename(db, fid) == "mine/secret.txt"
        assert _status(db, fid) == "active"

    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_folder_with_one_foreign_private_file_is_refused_whole(self, client, db, team, user):
        pub = _add(db, team, "docs/pub.txt", "olga", "public")
        hers = _add(db, team, "docs/deep/hers.txt", "mia", "private")
        r = _rename(client, team, user, "docs", "papers")
        assert r.status_code == 403, r.text
        assert _delete_folder(client, team, user, "docs").status_code == 403
        assert [_filename(db, f) for f in (pub, hers)] == ["docs/pub.txt", "docs/deep/hers.txt"]
        assert [_status(db, f) for f in (pub, hers)] == ["active", "active"]

    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_public_folders_as_before(self, client, db, team, user):
        fid = _add(db, team, "pub/one.txt", "mia", "public")
        assert _rename(client, team, user, "pub", "shared").status_code == 200
        assert _filename(db, fid) == "shared/one.txt"
        assert _delete_folder(client, team, user, "shared").status_code == 200
        assert _status(db, fid) == "deleted"


# ---------------------------------------------------------------------------
# POST /v1/files/upload with on_conflict=replace
# ---------------------------------------------------------------------------

def _upload(client, ws, user, name, on_conflict):
    r = client.post("/v1/files/upload", headers=_bearer(user, ws),
                    data={"network": ws["id"], "path": "docs", "on_conflict": on_conflict},
                    files=[("files", (name, b"new", "text/plain"))])
    assert r.status_code == 200, r.text
    return r.json()["data"]


class TestUploadReplace:

    def test_owner_replaces_her_private_file(self, client, db, team):
        fid = _add(db, team, "docs/a.txt", "mia", "private")
        data = _upload(client, team, "mia", "a.txt", "replace")
        assert data["files"][0]["filename"] == "docs/a.txt"
        assert data["files"][0]["replaced"] is True
        assert _status(db, fid) == "deleted"

    @pytest.mark.parametrize("mode", ["replace", "error"])
    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_an_unseen_file_keeps_its_name_and_is_not_told(self, client, db, team, user, mode):
        fid = _add(db, team, "docs/a.txt", "mia", "private")
        data = _upload(client, team, user, "a.txt", mode)
        assert data["skipped"] == []
        assert data["files"][0]["filename"] == "docs/a (2).txt"
        assert data["files"][0]["replaced"] is False
        assert _status(db, fid) == "active"

    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_read_only_file_is_not_replaced(self, client, db, team, user):
        fid = _add(db, team, "docs/a.txt", "mia", "private")
        _read_only(db, team, fid, user)
        data = _upload(client, team, user, "a.txt", "replace")
        assert data["files"] == []
        assert data["skipped"] == [{"filename": "a.txt", "reason": "no_access"}]
        assert _status(db, fid) == "active"

    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_public_file_replaced_as_before(self, client, db, team, user):
        fid = _add(db, team, "docs/a.txt", "mia", "public")
        data = _upload(client, team, user, "a.txt", "replace")
        assert data["files"][0]["filename"] == "docs/a.txt"
        assert _status(db, fid) == "deleted"


# ---------------------------------------------------------------------------
# One file: DELETE /v1/files/{id}, PUT /v1/files/{id}/content, PATCH /v1/files/{id}
# ---------------------------------------------------------------------------

def _delete(client, ws, user, fid):
    return client.delete(f"/v1/files/{fid}", headers=_bearer(user, ws))


def _edit(client, ws, user, fid):
    return client.put(f"/v1/files/{fid}/content", headers=_bearer(user, ws),
                      json={"network": ws["id"], "content": "# new"})


def _share(client, ws, user, fid):
    return client.patch(f"/v1/files/{fid}", headers=_bearer(user, ws),
                        json={"network": ws["id"], "visibility": "public"})


class TestOneFile:

    @pytest.mark.parametrize("route", [_delete, _edit, _share])
    def test_owner_allowed(self, client, db, team, route):
        fid = _add(db, team, "a.md", "mia", "private", "text/markdown")
        assert route(client, team, "mia", fid).status_code == 200

    @pytest.mark.parametrize("route", [_delete, _edit, _share])
    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_another_private_file_is_not_there(self, client, db, team, route, user):
        fid = _add(db, team, "a.md", "mia", "private", "text/markdown")
        assert route(client, team, user, fid).status_code == 404
        assert _status(db, fid) == "active"

    @pytest.mark.parametrize("route", [_delete, _edit, _share])
    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_read_only_file_is_refused(self, client, db, team, route, user):
        fid = _add(db, team, "a.md", "mia", "private", "text/markdown")
        _read_only(db, team, fid, user)
        assert route(client, team, user, fid).status_code == 403
        assert _status(db, fid) == "active"

    @pytest.mark.parametrize("route", [_delete, _edit])
    @pytest.mark.parametrize("user", ["olga", "vic"])
    def test_public_files_as_before(self, client, db, team, route, user):
        fid = _add(db, team, "a.md", "mia", "public", "text/markdown")
        assert route(client, team, user, fid).status_code == 200
