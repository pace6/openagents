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


def _rename(client, ws, user, path, new_path):
    return client.patch("/v1/files/folders", headers=_bearer(user, ws),
                        json={"network": ws["id"], "path": path, "new_path": new_path})


def _delete_folder(client, ws, user, path):
    return client.delete(f"/v1/files/folders?network={ws['id']}&path={path}", headers=_bearer(user, ws))


class TestFolders:
    def test_owner_renames_and_deletes_her_folder(self, client, db, team):
        fid = _add(db, team, "mine/secret.txt", "mia", "private")
        assert _rename(client, team, "mia", "mine", "ours").status_code == 200
        assert _filename(db, fid) == "ours/secret.txt"
        assert _delete_folder(client, team, "mia", "ours").status_code == 200
        assert _status(db, fid) == "deleted"
