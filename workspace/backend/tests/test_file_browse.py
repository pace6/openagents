"""
Tests for the folder-aware file endpoints:

    GET  /v1/files/browse   list one folder — its subfolders and its files
    POST /v1/files/upload   upload into a folder, keeping the filename

Both are additions. `GET /v1/files` pages at 50 records and leaves the client
to rebuild folders and counts from whatever slice it got; `POST /v1/files`
rewrites bare names into uploaded_files/<timestamp>_<name>. Neither behaviour
changes — these tests cover the new endpoints alongside them.
"""

from datetime import datetime, timedelta, timezone
import pytest
from app.models import FileRecord


BASE_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _headers(workspace):
    return {"X-Workspace-Token": workspace["token"]}


def _add_files(db, workspace, entries):
    """
    Insert file records directly.

    Going through the upload API would add indirection these read-only
    endpoints don't exercise — and a storage round-trip per fixture file.
    `entries` is (filename, content_type, size); created_at increases with the
    index so ordering has something to sort on.
    """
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


def _browse(client, workspace, **params):
    query = "&".join(f"{k}={v}" for k, v in params.items())
    resp = client.get(
        f"/v1/files/browse?network={workspace['id']}{'&' + query if query else ''}",
        headers=_headers(workspace),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture
def populated(db, workspace):
    """
    A small tree:

        docs/report.pdf
        docs/notes.md
        docs/deep/data.csv
        media/shot.png
        media/clip.mp4
        empty/.keep          (an empty folder)
        top.txt              (at the root)
    """
    _add_files(db, workspace, [
        ("docs/report.pdf", "application/pdf", 300),
        ("docs/notes.md", "text/markdown", 40),
        ("docs/deep/data.csv", "text/csv", 120),
        ("media/shot.png", "image/png", 900),
        ("media/clip.mp4", "video/mp4", 5000),
        ("top.txt", "text/plain", 10),
        ("empty/.keep", "application/octet-stream", 0),
    ])
    return workspace


class TestBrowseRecursive:
    def test_flattens_the_whole_subtree(self, client, populated):
        data = _browse(client, populated, recursive="true")["data"]

        assert {f["relative_name"] for f in data["files"]} == {
            "docs/report.pdf", "docs/notes.md", "docs/deep/data.csv",
            "media/shot.png", "media/clip.mp4", "top.txt",
        }
        assert data["total"] == 6


def _upload(client, workspace, files, **fields):
    """files: list of (filename, content, content_type)."""
    resp = client.post(
        "/v1/files/upload",
        data={"network": workspace["id"], **fields},
        files=[("files", f) for f in files],
        headers=_headers(workspace),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestUploadToFolder:

    def test_uploads_several_files_at_once(self, client, workspace):
        body = _upload(
            client, workspace,
            [
                ("a.txt", b"a", "text/plain"),
                ("b.png", b"b", "image/png"),
                ("c.csv", b"c", "text/csv"),
            ],
            path="batch",
        )

        assert body["data"]["uploaded_count"] == 3
        assert {f["name"] for f in body["data"]["files"]} == {"a.txt", "b.png", "c.csv"}
