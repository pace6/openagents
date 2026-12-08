"""A soft delete and a purge share the production record and content adapters."""

import pytest

from app.storage import get_file_store

from datetime import datetime, timedelta, timezone
from app.models import FileRecord


@pytest.mark.smoke
def test_purge_removes_the_stored_bytes(client, workspace):
    """Soft delete keeps the bytes; purge is what actually frees them."""
    resp = client.post(
        "/v1/files/upload",
        data={"network": workspace["id"], "path": "docs"},
        files=[("files", ("real.txt", b"payload", "text/plain"))],
        headers={"X-Workspace-Token": workspace["token"]},
    )
    file_id = resp.json()["data"]["files"][0]["id"]

    store = get_file_store()
    key = f"{workspace['id']}/{file_id}/real.txt"
    assert store.exists(key)

    headers = {"X-Workspace-Token": workspace["token"]}
    response = client.post("/v1/files/trash", headers=headers,
                           json={"network": workspace["id"], "file_ids": [file_id]})
    assert response.status_code == 200, response.text
    assert store.exists(key)        # still recoverable

    response = client.post("/v1/files/trash/purge", headers=headers,
                           json={"network": workspace["id"], "all": True})
    assert response.status_code == 200, response.text
    assert not store.exists(key)


BASE_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _headers(workspace):
    return {"X-Workspace-Token": workspace["token"]}


def _add_files(db, workspace, entries):
    """Insert active file records directly. `entries` is (filename, content_type, size)."""
    for i, (filename, content_type, size) in enumerate(entries):
        db.add(FileRecord(
            workspace_id=workspace["id"],
            filename=filename,
            content_type=content_type,
            size=size,
            storage_key=f"test/{workspace['id']}/{i}",
            uploaded_by="human:user",
            status="active",
            created_at=BASE_TIME + timedelta(minutes=i),
        ))
    db.commit()


def _trash(client, workspace, **body):
    resp = client.post(
        "/v1/files/trash",
        json={"network": workspace["id"], **body},
        headers=_headers(workspace),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _restore(client, workspace, **body):
    resp = client.post(
        "/v1/files/trash/restore",
        json={"network": workspace["id"], **body},
        headers=_headers(workspace),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _browse_names(client, workspace, path=""):
    resp = client.get(
        f"/v1/files/browse?network={workspace['id']}&path={path}&recursive=true",
        headers=_headers(workspace),
    )
    return [f["relative_name"] for f in resp.json()["data"]["files"]]


@pytest.fixture
def populated(db, workspace):
    """
        docs/report.pdf
        docs/notes.md
        docs/deep/data.csv
        media/shot.png
        top.txt
        empty/.keep
    """
    _add_files(db, workspace, [
        ("docs/report.pdf", "application/pdf", 300),
        ("docs/notes.md", "text/markdown", 40),
        ("docs/deep/data.csv", "text/csv", 120),
        ("media/shot.png", "image/png", 900),
        ("top.txt", "text/plain", 10),
        ("empty/.keep", "application/octet-stream", 0),
    ])
    return workspace


class TestRestore:
    def test_restores_a_folder_whole(self, client, populated):
        trash_id = _trash(client, populated, paths=["docs"])["data"]["entries"][0]["trash_id"]

        _restore(client, populated, trash_ids=[trash_id])

        assert sorted(_browse_names(client, populated, "docs")) == [
            "deep/data.csv", "notes.md", "report.pdf",
        ]
