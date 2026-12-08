"""PostgreSQL checks of issue discussion and signal ports."""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.business.issues import IssueAuthor
from app.business.conversations import Message
from app.business.room_messages import RoomChanges, RoomMessageStaging, RoomNotice
from app.business.rooms import RoomLifecyclePort
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.issue_discussion import PostgresIssueDiscussionStore, PostgresIssueWorkRooms
from app.infrastructure.postgres.issues import PostgresIssueBoards, PostgresIssueSignals, PostgresIssues
from app.infrastructure.postgres.room_messages import PostgresRoomPosting, open_room_post_scope
from app.models import Channel, EventRecord, Issue, IssueBoard, IssueComment, NotificationRecord, User, Workspace, WorkspaceMembership
from tests.postgres_helpers import pg  # noqa: F401


@pytest.fixture
def member_issue(db):
    """Seed the issue with its signed creator as its only assignee and follower."""
    workspace = Workspace(name="Issues")
    member = User(email="member@issue.test", display_name="Member")
    db.add_all([workspace, member])
    db.flush()
    db.add(WorkspaceMembership(workspace_id=workspace.id, user_id=member.id, role="member"))
    issue = Issue(id="card", workspace_id=workspace.id, number=1, title="100%_ready",
                  created_by="human:member@issue.test", assignee="human:member@issue.test")
    db.add(issue)
    db.flush()
    return issue


def test_discussion_reads_the_saved_comments_without_rooms(db, member_issue):
    """IssueDiscussionStore.discussion returns saved human and bot comments without a linked room."""
    issue = member_issue
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    db.add_all([
        IssueComment(id="labels", issue_id=issue.id, author=issue.created_by, kind="activity",
                     content="updated labels: Release", created_at=now),
        IssueComment(id="human", issue_id=issue.id, author=issue.created_by, kind="comment",
                     content="Please check the release.", created_at=now + timedelta(seconds=1)),
        IssueComment(id="bot", issue_id=issue.id, author="openagents:agent-alpha", kind="comment",
                     content="Posted by a bot.", created_at=now + timedelta(seconds=2)),
    ])
    db.commit()

    with open_read_scope(db, issue.workspace_id):
        discussion = PostgresIssueDiscussionStore().discussion(issue, [])

    comments = [(entry["id"], entry["content"]) for entry in discussion if entry["kind"] == "comment"]
    assert comments[:1] == [("human", "Please check the release.")]
    assert discussion[-1]["author"] == "openagents:agent-alpha"


def test_issue_assignment_signal_skips_the_acting_member(db, member_issue):
    """IssueSignals.assigned suppresses a notification when the assignee is the actor."""
    issue = member_issue
    author = IssueAuthor(issue.created_by, "Member")
    with open_read_scope(db, issue.workspace_id):
        PostgresIssueSignals().assigned(issue, author)
        db.commit()

    assert db.scalars(select(NotificationRecord).where(NotificationRecord.channel_name == f"issue:{issue.id}")).all() == []


def test_issue_work_event_access_reads_the_workspace_after_an_earlier_commit(db, pg):
    """IssueWorkRooms.event_write_allowed rereads a Workspace deleted during work dispatch."""
    workspace = Workspace(name="Issue work", require_login=True, password_hash="issue-work-credential")
    db.add(workspace)
    db.flush()
    workspace_id = workspace.id
    db.commit()
    rooms = PostgresIssueWorkRooms(Mock(spec=RoomLifecyclePort), Mock(spec=RoomMessageStaging), nullcontext, None)

    with open_read_scope(db, workspace_id):
        assert rooms.event_write_allowed()
        db.commit()
        with Session(pg) as writer:
            writer.get(Workspace, workspace_id).status = "deleted"
            writer.commit()
        assert not rooms.event_write_allowed()


def test_save_persists_an_issue_roster_tombstone(db, pg, member_issue):
    """Issues.save persists the removed entry for a previously inferred agent."""
    issue = member_issue
    issue_id = issue.id
    db.commit()
    removed = [{"source": "openagents:agent-alpha", "name": "agent-alpha", "removed": True}]
    with open_read_scope(db, issue.workspace_id):
        issue.participants = removed
        PostgresIssues().save(issue)
        db.commit()

    with Session(pg) as reader:
        assert reader.get(Issue, issue_id).participants == removed


def test_delete_removes_the_board_row_on_commit(db, pg, member_issue):
    """Boards.delete removes the board after its issues have moved to Team."""
    workspace_id = member_issue.workspace_id
    board = IssueBoard(id="shipping", workspace_id=workspace_id, name="Shipping",
                       created_by=member_issue.created_by)
    db.add(board)
    db.commit()

    with open_read_scope(db, workspace_id):
        PostgresIssueBoards().delete(board)
        db.commit()

    with Session(pg) as reader:
        assert reader.get(IssueBoard, "shipping") is None


def test_stage_room_changes_saves_one_agent_access_notice(db, pg, member_issue):
    """RoomPosting.stage saves the notice accompanying a held-back Issue request."""
    workspace_id = member_issue.workspace_id
    room = Channel(workspace_id=workspace_id, name="issue-work-existing", status="active", visibility="public")
    db.add(room)
    db.commit()
    target = "channel/issue-work-existing"
    post = Message("issue-post", workspace_id, "workspace.message.posted", "human:asker@issue.test", target,
                   100, {"content": "@agent-alpha Machine request"}, {"target_agents": ["__no_response__"]}, "network")
    changes = RoomChanges(notices=(RoomNotice("agent-alpha wasn’t asked to work", "agent_access_required"),))
    posting = PostgresRoomPosting(Mock(), Mock(), Mock())

    with open_room_post_scope(db, workspace_id):
        posting.stage(post, changes)
        db.commit()

    with Session(pg) as reader:
        (notice,) = reader.scalars(select(EventRecord).where(EventRecord.target == target)).all()
        assert (notice.source, notice.metadata_["system_notice"]) == ("system:workspace", "agent_access_required")
