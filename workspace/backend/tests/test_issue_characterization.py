"""Production-wire characterizations for the Issues refactor (#139)."""

from contextlib import contextmanager
from typing import NamedTuple
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, event, select
from sqlalchemy.orm import Session

from app.models import (
    ApprovalRequest,
    Channel,
    EventRecord,
    Issue,
    IssueComment,
    IssueThread,
    ResourceGrant,
    WorkspaceMember,
)
from app.services import cloud_agent
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.test_visibility import no_push  # noqa: F401


def url(ws, suffix=""):
    return f"/v1/issues{suffix}?network={ws['id']}"


def create(client, ws, headers, title="Inspect checkout", **fields):
    return saved(client.post(url(ws), headers=headers, json={"title": title, **fields}))


def add_agent(client, ws, issue_id, headers):
    saved(client.post(url(ws, f"/{issue_id}/participants"), headers=headers,
                      json={"participants": [{"kind": "agent", "id": "agent-alpha"}]}))


def comment(client, ws, issue_id, headers, content, **fields):
    return client.post(url(ws, f"/{issue_id}/comments"), headers=headers, json={"content": content, **fields})


class WorkState(NamedTuple):
    status: str
    comments: int
    work_rooms: int
    links: int
    room_posts: int


@contextmanager
def committed_work(db, ws, issue_id):
    """Read committed domain data on a separate connection at each request commit."""
    engine = db.get_bind()
    states = []

    def record(session):
        if session.get_bind() is not engine or session.in_nested_transaction():
            return
        with Session(engine) as other:
            names = other.scalars(select(Channel.name).where(
                Channel.workspace_id == ws["id"], Channel.name.startswith("issue-work-")
            )).all()
            state = WorkState(
                other.get(Issue, issue_id).status,
                len(other.scalars(select(IssueComment.id).where(IssueComment.issue_id == issue_id)).all()),
                len(names),
                len(other.scalars(select(IssueThread.channel_id).where(IssueThread.issue_id == issue_id)).all()),
                len(other.scalars(select(EventRecord.id).where(
                    EventRecord.network_id == ws["id"], EventRecord.type == "workspace.message.posted",
                    EventRecord.target.in_([f"channel/{name}" for name in names]),
                )).all()),
            )
        if not states or states[-1] != state:
            states.append(state)

    event.listen(Session, "after_commit", record)
    try:
        yield states
    finally:
        event.remove(Session, "after_commit", record)


DISPATCH_FAILED = (
    "Your comment was saved, but the agent request could not be delivered. "
    "Check the linked work before trying again."
)


def make_agent_private(db, ws):
    db.get(WorkspaceMember, (ws["id"], "agent-alpha")).owner_email = "owner@issue.test"
    db.execute(delete(ResourceGrant).where(
        ResourceGrant.workspace_id == ws["id"],
        ResourceGrant.resource_kind == "agent",
        ResourceGrant.resource_id == "agent-alpha",
    ))
    db.commit()


@pytest.mark.smoke
def test_issue_agent_request_waits_for_its_owner_to_approve_and_release(
    client, db, workspace, sign_in, monkeypatch
):
    owner = sign_in(workspace, "owner")
    asker = sign_in(workspace, "asker")
    issue = create(client, workspace, owner)
    iid = issue["id"]
    make_agent_private(db, workspace)
    add_agent(client, workspace, iid, owner)
    saved(client.post(url(workspace, f"/{iid}/participants"), headers=owner,
                      json={"participants": [{"kind": "human", "id": "asker@issue.test"}]}))
    sharing_url = url(workspace, f"/{iid}/my-agent-sharing")
    approved = AsyncMock()
    monkeypatch.setattr(cloud_agent, "invoke_cloud_agents", approved)

    assert saved(client.patch(sharing_url, headers=owner, json={"mode": "approval"})) == {"mode": "approval"}
    with committed_work(db, workspace, iid) as held:
        result = saved(comment(client, workspace, iid, asker, "@agent-alpha Please investigate"))
    assert held[0] == WorkState("open", 1, 0, 0, 0)
    assert held[1] == WorkState("open", 1, 1, 0, 0)
    assert held[2] == WorkState("open", 1, 1, 1, 0)
    assert held[3:] == [WorkState("open", 1, 1, 1, 2), WorkState("in_progress", 1, 1, 1, 2)]
    db.expire_all()
    card = db.scalar(select(ApprovalRequest).where(ApprovalRequest.workspace_id == workspace["id"]))
    assert (card.kind, card.status, card.assignee_email, card.channel_name) == (
        "issue_agent_request", "pending", "owner@issue.test", result["channel_name"],
    )
    assert approved.await_args.args[1]["metadata"]["target_agents"] == ["__no_response__"]
    discussion = saved(client.get(url(workspace, f"/{iid}"), headers=owner))["comments"]
    assert [item["id"] for item in discussion if item["kind"] == "approval"] == [card.id]
    assert card.policy_requirements["members"] == ["owner@issue.test"]
    approved.reset_mock()
    saved(client.post(f"/v1/approvals/{card.id}/approve", headers=owner, json={"network": workspace["id"]}))
    db.refresh(card)
    assert card.status == "approved"
    event_row = db.get(EventRecord, card.resolution_event_id)
    assert event_row.metadata_["target_agents"] == ["agent-alpha"]
    assert approved.await_args.args[1]["id"] == card.resolution_event_id
