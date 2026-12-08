"""PostgreSQL checks of issue discussion and signal ports."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.business.issues import IssueAuthor
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.issue_discussion import PostgresIssueDiscussionStore
from app.infrastructure.postgres.issues import PostgresIssueSignals
from app.models import Issue, IssueComment, NotificationRecord, User, Workspace, WorkspaceMembership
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


@pytest.mark.parametrize("method, args", [
    pytest.param("assigned", (), id="IssueSignals.assigned"),
    pytest.param("activity", ("Please check the release.", "commented on"), id="IssueSignals.activity"),
])
def test_issue_signal_skips_the_acting_member(db, member_issue, method, args):
    """IssueSignals.assigned and IssueSignals.activity skip the actor in their own audience."""
    issue = member_issue
    author = IssueAuthor(issue.created_by, "Member")
    with open_read_scope(db, issue.workspace_id):
        getattr(PostgresIssueSignals(), method)(issue, author, *args)
        db.commit()

    assert db.scalars(select(NotificationRecord).where(NotificationRecord.channel_name == f"issue:{issue.id}")).all() == []
