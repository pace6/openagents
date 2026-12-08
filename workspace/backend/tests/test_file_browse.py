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


class TestBrowseOneLevel:
    def test_root_lists_top_level_folders_only(self, client, populated):
        data = _browse(client, populated)["data"]

        assert [f["path"] for f in data["folders"]] == ["docs", "empty", "media"]
        # docs/deep is a level down — it belongs to the next call
        assert "docs/deep" not in [f["path"] for f in data["folders"]]

    def test_root_lists_root_files_only(self, client, populated):
        data = _browse(client, populated)["data"]

        assert [f["relative_name"] for f in data["files"]] == ["top.txt"]
        assert data["total"] == 1

    def test_folder_counts_describe_the_subtree(self, client, populated):
        folders = {f["path"]: f for f in _browse(client, populated)["data"]["folders"]}

        assert folders["docs"]["file_count"] == 2      # report.pdf, notes.md
        assert folders["docs"]["total_count"] == 3     # + deep/data.csv
        assert folders["docs"]["folder_count"] == 1    # deep — so it can expand
        assert folders["media"]["folder_count"] == 0   # a leaf: no expander
        assert folders["docs"]["name"] == "docs"

    def test_empty_folder_is_listed_but_holds_nothing(self, client, populated):
        folders = {f["path"]: f for f in _browse(client, populated)["data"]["folders"]}

        assert folders["empty"]["file_count"] == 0
        assert folders["empty"]["total_count"] == 0
        assert folders["empty"]["folder_count"] == 0

    def test_keep_placeholders_are_never_files(self, client, populated):
        data = _browse(client, populated, path="empty")["data"]

        assert data["files"] == []
        assert data["total"] == 0

    def test_a_folders_wire_fields_join_the_browsed_path_and_its_relative_path(self, client, populated):
        nested = _browse(client, populated, path="docs", recursive="true")["data"]["folders"]
        at_root = {f["path"]: f for f in _browse(client, populated, recursive="true")["data"]["folders"]}

        assert nested == [{"name": "deep", "path": "docs/deep", "relative_path": "deep", "depth": 0,
                           "file_count": 1, "folder_count": 0, "total_count": 1}]
        assert at_root["docs/deep"] == {"name": "deep", "path": "docs/deep", "relative_path": "docs/deep",
                                        "depth": 1, "file_count": 1, "folder_count": 0, "total_count": 1}


class TestBrowseRecursive:
    def test_flattens_the_whole_subtree(self, client, populated):
        data = _browse(client, populated, recursive="true")["data"]

        assert {f["relative_name"] for f in data["files"]} == {
            "docs/report.pdf", "docs/notes.md", "docs/deep/data.csv",
            "media/shot.png", "media/clip.mp4", "top.txt",
        }
        assert data["total"] == 6

    def test_returns_every_descendant_folder(self, client, populated):
        data = _browse(client, populated, recursive="true")["data"]

        assert [f["path"] for f in data["folders"]] == [
            "docs", "docs/deep", "empty", "media",
        ]
        assert {f["path"]: f["depth"] for f in data["folders"]}["docs/deep"] == 1


class TestBrowseInclude:
    def test_files_only(self, client, populated):
        data = _browse(client, populated, include="files")["data"]

        assert data["folders"] == []
        assert data["files"]

    def test_folders_only(self, client, populated):
        data = _browse(client, populated, include="folders")["data"]

        assert data["folders"]
        assert data["files"] == []
        assert data["total"] == 0


class TestBrowseSearch:
    def test_matches_files_by_name(self, client, populated):
        data = _browse(client, populated, recursive="true", q="report")["data"]

        assert [f["relative_name"] for f in data["files"]] == ["docs/report.pdf"]

    def test_is_case_insensitive(self, client, populated):
        data = _browse(client, populated, recursive="true", q="REPORT")["data"]

        assert data["total"] == 1

    def test_matches_folders_by_their_own_name(self, client, populated):
        """A folder matches on what it's called, not on what's inside it."""
        data = _browse(client, populated, recursive="true", q="report")["data"]

        # docs holds report.pdf, but docs isn't called "report"
        assert data["folders"] == []
        assert [f["relative_name"] for f in data["files"]] == ["docs/report.pdf"]

    def test_matches_files_on_their_path_too(self, client, populated):
        """Searching a folder's name is a reasonable way to ask for its files."""
        data = _browse(client, populated, recursive="true", q="deep")["data"]

        assert [f["path"] for f in data["folders"]] == ["docs/deep"]
        assert [f["relative_name"] for f in data["files"]] == ["docs/deep/data.csv"]

    def test_combines_with_the_type_filter(self, client, populated):
        data = _browse(client, populated, recursive="true", q="docs", type="documents")["data"]

        assert data["total"] == 2      # report.pdf + notes.md, not deep/data.csv
        assert data["type_counts"] == {"documents": 2, "sheets": 1}

    def test_wildcards_are_literal(self, client, db, workspace):
        _add_files(db, workspace, [
            ("logs/100%_done.txt", "text/plain", 10),
            ("logs/other.txt", "text/plain", 10),
        ])
        data = _browse(client, workspace, recursive="true", q="100%25_")["data"]

        assert [f["name"] for f in data["files"]] == ["100%_done.txt"]


class TestBrowseTypeCounts:
    def test_counts_cover_the_whole_scope(self, client, populated):
        data = _browse(client, populated, recursive="true")["data"]

        assert data["type_counts"] == {
            "documents": 3,   # report.pdf, notes.md, top.txt
            "sheets": 1,      # data.csv
            "images": 1,      # shot.png
            "video": 1,       # clip.mp4
        }
        assert data["scope_total"] == 6

    def test_filtering_narrows_files_but_not_counts(self, client, populated):
        data = _browse(client, populated, recursive="true", type="images")["data"]

        assert data["total"] == 1
        assert data["files"][0]["relative_name"] == "media/shot.png"
        # the menu still has to say what the other types would give you
        assert data["type_counts"]["documents"] == 3
        assert data["scope_total"] == 6


class TestBrowseSortingAndPaging:
    def test_sorts_by_size_largest_first(self, client, populated):
        data = _browse(client, populated, recursive="true", sort="size")["data"]
        sizes = [f["size"] for f in data["files"]]

        assert sizes == sorted(sizes, reverse=True)

    def test_sorts_by_recency_newest_first(self, client, populated):
        data = _browse(client, populated, recursive="true", sort="recent")["data"]
        stamps = [f["created_at"] for f in data["files"]]

        assert stamps == sorted(stamps, reverse=True)

    def test_order_overrides_the_default_direction(self, client, populated):
        data = _browse(client, populated, recursive="true", sort="size", order="asc")["data"]
        sizes = [f["size"] for f in data["files"]]

        assert sizes == sorted(sizes)

    def test_paging_walks_the_whole_scope(self, client, populated):
        seen = []
        for offset in (0, 2, 4, 6):
            data = _browse(client, populated, recursive="true", limit=2, offset=offset)["data"]
            assert data["total"] == 6      # total is the scope, not the page
            seen.extend(f["relative_name"] for f in data["files"])

        assert len(seen) == 6 and len(set(seen)) == 6

    def test_sees_past_the_flat_list_page_limit(self, client, db, workspace):
        """The whole point: GET /v1/files caps at 50, browse doesn't."""
        _add_files(db, workspace, [
            (f"bulk/file-{i:03d}.txt", "text/plain", 10) for i in range(60)
        ])

        flat = client.get(
            f"/v1/files?network={workspace['id']}", headers=_headers(workspace)
        ).json()["data"]
        assert len(flat["files"]) == 50        # unchanged, still paging

        data = _browse(client, workspace, path="bulk", limit=500)["data"]
        assert data["total"] == 60
        assert len(data["files"]) == 60

        folder = _browse(client, workspace)["data"]["folders"][0]
        assert folder["file_count"] == 60
        assert folder["total_count"] == 60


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
    def test_no_path_lands_at_the_root(self, client, workspace):
        body = _upload(client, workspace, [("top.txt", b"x", "text/plain")])

        assert body["data"]["files"][0]["filename"] == "top.txt"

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


class TestUploadConflicts:
    def test_renaming_counts_up(self, client, workspace):
        for _ in range(3):
            _upload(client, workspace, [("a.txt", b"x", "text/plain")], path="docs")

        names = {f["name"] for f in _browse(client, workspace, path="docs")["data"]["files"]}
        assert names == {"a.txt", "a (2).txt", "a (3).txt"}

    def test_two_files_of_the_same_name_in_one_request(self, client, workspace):
        body = _upload(
            client, workspace,
            [("dup.txt", b"1", "text/plain"), ("dup.txt", b"2", "text/plain")],
            path="docs",
        )

        assert {f["name"] for f in body["data"]["files"]} == {"dup.txt", "dup (2).txt"}

    def test_a_dotfile_keeps_its_whole_name(self, client, workspace):
        _upload(client, workspace, [(".env", b"1", "text/plain")], path="cfg")
        body = _upload(client, workspace, [(".env", b"2", "text/plain")], path="cfg")

        assert body["data"]["files"][0]["name"] == ".env (2)"

    def test_error_mode_skips_the_clashing_file(self, client, workspace):
        _upload(client, workspace, [("r.txt", b"v1", "text/plain")], path="docs")
        body = _upload(
            client, workspace,
            [("r.txt", b"v2", "text/plain"), ("new.txt", b"x", "text/plain")],
            path="docs", on_conflict="error",
        )
        data = body["data"]

        assert data["skipped"] == [{"filename": "r.txt", "reason": "exists"}]
        assert [f["name"] for f in data["files"]] == ["new.txt"]
