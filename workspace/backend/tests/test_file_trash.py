"""A soft delete and a purge share the production record and content adapters."""

import pytest

from app.storage import get_file_store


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
