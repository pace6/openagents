"""Issues get a per-workspace number used in short links (/issues/42)."""

from tests.test_issues import create, headers, path


def second_workspace(client):
    resp = client.post("/v1/workspaces", json={
        "name": "Other", "agent_name": "agent-beta", "creator_email": "other@example.com",
    })
    assert resp.status_code == 200
    data = resp.json()["data"]
    return {"id": data["workspaceId"], "token": data["token"]}


def test_numbers_count_up_per_workspace(client, workspace):
    first, second = create(client, workspace), create(client, workspace, title="Second")
    other = create(client, second_workspace(client))
    assert (first["number"], second["number"], other["number"]) == (1, 2, 1)
