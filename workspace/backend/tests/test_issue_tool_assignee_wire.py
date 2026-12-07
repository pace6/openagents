"""Signed issue tools keep their distinct unknown-assignee errors."""

from sqlalchemy import select

from app.config import config
from app.models import Issue, IssueComment, NotificationRecord
from app.services import bot_issues
from tests.test_bot_tools import ASKER, _team


def test_bot_issue_tools_keep_distinct_unknown_assignee_errors(client, db, workspace, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "issue-assignee-test-secret-at-least-32-bytes")
    agent = _team(db, workspace)
    issue = Issue(workspace_id=workspace["id"], number=1, title="Review stock", created_by=f"human:{ASKER}")
    db.add(issue)
    db.commit()
    reference = bot_issues.run_reference(agent, "channel/general", f"human:{ASKER}")

    def call(tool, args):
        response = client.post("/v1/bot-tools", json={"reference": reference, "tool": tool, "args": args})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    unknown = "absent@issue.test"
    prefix = f'"{unknown}" is not a person of this team. Use "asker", a team member\'s email, '
    assert call("workspace_create_issue", {"title": "Refused", "assignee": unknown}) == {
        "ok": False, "text": prefix + "or leave assignee out.",
    }
    assert call("workspace_update_issue", {"number": 1, "assignee": unknown}) == {
        "ok": False, "text": prefix + 'or "none".',
    }
    assert db.scalars(select(Issue.id).where(Issue.workspace_id == workspace["id"])).all() == [issue.id]
    db.refresh(issue)
    assert issue.assignee is None
    assert db.scalars(select(IssueComment.id).where(IssueComment.issue_id == issue.id)).all() == []
    assert db.scalars(select(NotificationRecord.id).where(NotificationRecord.channel_name == f"issue:{issue.id}")).all() == []
