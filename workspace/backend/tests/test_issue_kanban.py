from tests.test_issue_boards import make_board, make_issue, url
from tests.test_visibility import _bearer, people, no_push  # noqa: F401


def move(client, ws, card, status, before=None, user="mia", board="team"):
    return client.post(url(ws, f"/{card}/move"), headers=_bearer(user, ws),
                       json={"board": board, "status": status, "before": before})


def cards(client, ws, status, user="mia"):
    return client.get(url(ws) + f"&board=team&kanban=true&status={status}",
                      headers=_bearer(user, ws)).json()["data"]["issues"]


def test_shared_order_close_reopen_and_existing_status_history(client, workspace, people):
    a, b, c = [make_issue(client, workspace, n)["id"] for n in "ABC"]
    assert [i["id"] for i in cards(client, workspace, "open")] == [c, b, a]
    assert move(client, workspace, a, "open", c).status_code == 200
    assert [i["id"] for i in cards(client, workspace, "open", "adam")] == [a, c, b]
    for status in ("in_progress", "paused", "verifying", "closed", "open"):
        assert move(client, workspace, a, status).json()["data"]["status"] == status
        assert cards(client, workspace, status, "adam")[-1]["id"] == a
    detail = client.get(url(workspace, f"/{a}"), headers=_bearer("mia", workspace)).json()["data"]
    assert [c["content"] for c in detail["comments"] if c["kind"] == "status"][-2:] == ["verifying → closed", "closed → open"]


def test_conflict_and_viewer_do_not_move_card(client, workspace, people):
    a = make_issue(client, workspace, "A")["id"]
    board = make_board(client, workspace, "Elsewhere").json()["data"]["id"]
    b = make_issue(client, workspace, "B", board_id=board)["id"]
    assert cards(client, workspace, "open")[0]["can_drag"]
    assert not cards(client, workspace, "open", "vic")[0]["can_drag"]
    assert move(client, workspace, a, "closed", user="vic").status_code == 403
    assert move(client, workspace, a, "closed", b).status_code == 409
    assert move(client, workspace, a, "closed", board=board).status_code == 409
    assert [i["id"] for i in cards(client, workspace, "open")] == [a]


def test_repeated_inserts_in_same_gap(client, workspace, people):
    ids = [make_issue(client, workspace, str(i))["id"] for i in range(15)]
    anchor = ids[0]
    for card in ids[2:]:
        assert move(client, workspace, card, "open", anchor).status_code == 200
    assert [i["id"] for i in cards(client, workspace, "open")] == [ids[1], *ids[2:], anchor]
