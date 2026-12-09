"""Approval and public-link commit boundaries through the v80 HTTP routes."""

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.models import (
    ApprovalRequest,
    Channel,
    EventRecord,
    IssueThread,
    KanbanTask,
    NotificationRecord,
)
from tests.approval_helpers import ask, decide
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.scheduler_helpers import room, route


@pytest.fixture
def named_reviewers(client, engine, workspace, sign_in):
    first = sign_in(workspace, "first-reviewer")
    second = sign_in(workspace, "second-reviewer")
    first_email, second_email = "first-reviewer@issue.test", "second-reviewer@issue.test"
    approval_id = saved(ask(client, workspace))["id"]
    with Session(engine) as writer:
        approval = writer.get(ApprovalRequest, approval_id)
        approval.assignee_email = None
        approval.policy_requirements = {
            "members": [first_email, second_email], "approved_by": [],
            "role_required": None, "role_approved": False,
        }
        writer.commit()
    return approval_id, first, second, first_email, second_email


def test_partial_vote_and_notice_are_visible_at_the_early_commit(client, engine, workspace, named_reviewers):
    approval_id, first, _, first_email, _ = named_reviewers
    observed = []
    writer = None

    def identify_writer(session, _context, _instances):
        nonlocal writer
        if session.get_bind() is engine and any(
            isinstance(row, ApprovalRequest) and row.id == approval_id for row in session.dirty
        ):
            writer = session

    def observe_commit(session):
        if session is not writer or session.in_nested_transaction():
            return
        with Session(engine) as reader:
            row = reader.get(ApprovalRequest, approval_id)
            notices = reader.scalars(select(EventRecord).where(
                EventRecord.metadata_["approval_id"].as_string() == approval_id,
                EventRecord.source == f"human:{first_email}",
            )).all()
            observed.append((row.status, row.policy_requirements["approved_by"], row.resolution_event_id,
                             [notice.payload["message_type"] for notice in notices]))

    event.listen(Session, "before_flush", identify_writer)
    event.listen(Session, "after_commit", observe_commit)
    try:
        assert saved(decide(client, workspace, approval_id, first))["status"] == "pending"
    finally:
        event.remove(Session, "before_flush", identify_writer)
        event.remove(Session, "after_commit", observe_commit)
    # Both the card helper's commit and the route's response commit are observed.
    assert observed == [("pending", [first_email], None, ["approval"])] * 2


def test_issue_retirement_expires_its_pending_approval_without_a_resolution_post(
    client, db, engine, workspace, sign_in,
):
    author = sign_in(workspace, "issue-author")
    issue = saved(client.post(route(workspace, "issues"), headers=author, json={"title": "Review report"}))
    work_room = room(db, workspace, "issue-work-review")
    channel_id = db.scalar(select(Channel.id).where(Channel.workspace_id == workspace["id"],
                                                   Channel.name == work_room))
    db.add(IssueThread(issue_id=issue["id"], channel_id=channel_id))
    parked = KanbanTask(workspace_id=workspace["id"], title="Parked issue", channel_name=work_room,
                        status="need_input", created_by="human:issue-author@issue.test")
    db.add(parked)
    db.commit()
    approval_id = saved(ask(client, workspace, channel=work_room))["id"]
    other_id = saved(ask(client, workspace))["id"]

    saved(client.delete(route(workspace, f"issues/{issue['id']}"), headers=author))
    with Session(engine) as reader:
        approval = reader.get(ApprovalRequest, approval_id)
        assert approval.status == "expired" and approval.resolution_event_id is None
        assert reader.get(KanbanTask, parked.id).status == "need_input"
        assert reader.get(ApprovalRequest, other_id).status == "pending"
        notes = reader.scalars(select(NotificationRecord).where(NotificationRecord.action_ref == approval_id)).all()
        assert notes and all(note.status == "dismissed" for note in notes)
        events = reader.scalars(select(EventRecord).where(
            EventRecord.network_id == workspace["id"],
            EventRecord.metadata_["approval_id"].as_string() == approval_id)).all()
        assert [e.id for e in events] == [approval.request_event_id]
