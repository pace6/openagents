"""Issue boards: a fixed Team issues board plus boards people add."""
from tests.test_visibility import _bearer, people, no_push  # noqa: F401


def url(ws, suffix=""):
    return f"/v1/issues{suffix}?network={ws['id']}"


def make_board(client, ws, name, user="mia"):
    return client.post(url(ws, "/boards"), headers=_bearer(user, ws), json={"name": name})


def make_issue(client, ws, title, user="mia", **extra):
    response = client.post(url(ws), headers=_bearer(user, ws), json={"title": title, **extra})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def titles(client, ws, board=None, user="mia"):
    suffix = f"&board={board}" if board else ""
    response = client.get(url(ws) + suffix, headers=_bearer(user, ws))
    assert response.status_code == 200, response.text
    return sorted(i["title"] for i in response.json()["data"]["issues"])


def test_move_issue_between_boards(client, workspace, people):
    marketing = make_board(client, workspace, "Marketing").json()["data"]
    issue = make_issue(client, workspace, "Launch video")
    assert issue["board_id"] == "team"
    moved = client.patch(url(workspace, f"/{issue['id']}"), headers=_bearer("mia", workspace), json={"board_id": marketing["id"]})
    assert moved.status_code == 200 and moved.json()["data"]["board_id"] == marketing["id"]
    assert titles(client, workspace, "team") == []
    back = client.patch(url(workspace, f"/{issue['id']}"), headers=_bearer("mia", workspace), json={"board_id": "team"})
    assert back.json()["data"]["board_id"] == "team"
    detail = client.get(url(workspace, f"/{issue['id']}"), headers=_bearer("mia", workspace)).json()["data"]
    assert any("moved this issue to Marketing" in (c.get("content") or "") for c in detail.get("comments", []))
