"""The issue carries a stored position only in the lane where it was ranked."""

from app.models import Issue


def test_changing_lanes_clears_rank_but_saving_the_same_lane_preserves_it():
    issue = Issue(status="open", board_id="shipping", kanban_position=20)
    issue.set_status("open")
    issue.move_to_board("shipping")
    assert issue.kanban_position == 20

    issue.set_status("verifying")
    assert (issue.status, issue.board_id, issue.kanban_position) == ("verifying", "shipping", None)
    issue.kanban_position = 55
    issue.move_to_board(None)
    assert (issue.status, issue.board_id, issue.kanban_position) == ("verifying", None, None)
