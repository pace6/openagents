"""The public room lifecycle receipts and commit boundaries shared with v69."""

import pytest
from sqlalchemy import select

from app.config import config
from app.database import SessionLocal
from app.firebase_auth import mint_workspace_session
from app.models import Channel, ChannelMember, EventRecord, User, Workspace, WorkspaceMember, WorkspaceMembership


@pytest.fixture
def room_identities(db, workspace, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "room-lifecycle-test-signing-secret")
    workspace_row = db.get(Workspace, workspace["id"])
    owner_email, member_email = "room-owner@example.test", "room-member@example.test"
    workspace_row.creator_email = owner_email
    member = User(email=member_email)
    db.add(member)
    db.flush()
    db.add(WorkspaceMembership(workspace_id=workspace["id"], user_id=member.id, role="member"))
    db.commit()

    def bearer(email):
        token, _ = mint_workspace_session({"email": email})
        return {"Authorization": f"Bearer {token}"}

    return owner_email, member_email, bearer(owner_email), bearer(member_email)


def post_room_event(client, workspace, headers, kind, payload, *, source="human:user", target="core",
                    visibility="channel", metadata=None):
    return client.post("/v1/events", headers=headers, json={
        "type": f"network.channel.{kind}", "source": source, "target": target,
        "network": workspace["id"], "payload": payload, "visibility": visibility,
        "metadata": metadata or {},
    })


def test_transfer_commits_before_notification_failure(client, workspace, room_identities, monkeypatch):
    owner, member, headers, _ = room_identities
    made = post_room_event(client, workspace, headers, "create", {"name": "transfer-room"})
    assert made.status_code == 200, made.text
    room_id = made.json()["data"]["metadata"]["channel_id"]

    def fail_to_notify(*args, **kwargs):
        raise RuntimeError("notification unavailable")

    monkeypatch.setattr("app.routers.thread_access.notify", fail_to_notify)
    with pytest.raises(RuntimeError, match="notification unavailable"):
        client.patch("/v1/channels/transfer-room", headers=headers, json={
            "network": workspace["id"], "owner_email": member, "visibility": "public",
        })
    with SessionLocal() as reader:
        channel = reader.get(Channel, room_id)
        assert (channel.owner_email, channel.visibility) == (member, "public")
        saved = reader.scalar(select(EventRecord).where(
            EventRecord.network_id == workspace["id"], EventRecord.type == "network.channel.transfer",
        ))
        assert saved.payload == {"channel": "transfer-room", "from": owner, "to": member, "by": owner, "forced": False}


def test_rejected_transfer_rolls_back_the_other_settings(client, workspace, room_identities):
    owner, _, headers, _ = room_identities
    made = post_room_event(client, workspace, headers, "create", {"name": "rejected-transfer"})
    assert made.status_code == 200, made.text
    room_id = made.json()["data"]["metadata"]["channel_id"]
    response = client.patch("/v1/channels/rejected-transfer", headers=headers, json={
        "network": workspace["id"], "owner_email": "outsider@example.test", "visibility": "public",
    })
    assert response.status_code == 400, response.text
    assert "The new owner must be a member of this workspace" in response.text
    with SessionLocal() as reader:
        channel = reader.get(Channel, room_id)
        assert (channel.owner_email, channel.visibility) == (owner, "private")
        assert reader.scalar(select(EventRecord.id).where(
            EventRecord.network_id == workspace["id"], EventRecord.type == "network.channel.transfer",
        )) is None


def created_room_after_failure(network, prefix, *, title=None):
    with SessionLocal() as reader:
        query = select(Channel).where(Channel.workspace_id == network, Channel.name.startswith(prefix))
        if title:
            query = query.where(Channel.title == title)
        room = reader.execute(query).scalar_one_or_none()
        assert room is not None
        assert reader.scalar(select(EventRecord).where(
            EventRecord.network_id == network, EventRecord.target == f"channel/{room.name}",
            EventRecord.type == "network.channel.create",
        )) is not None
        assert reader.scalar(select(EventRecord.id).where(
            EventRecord.network_id == network, EventRecord.target == f"channel/{room.name}",
            EventRecord.type == "workspace.message.posted",
        )) is None
        return room


@pytest.mark.parametrize(("parent", "prefix", "status"), [
    ("sharing", "session-", 500), ("agent_services", "service-", 502), ("issues", "issue-work-", 200),
])
def test_request_parent_preserves_its_earlier_room_after_rejected_kickoff(
        client, db, workspace, room_identities, monkeypatch, parent, prefix, status):
    from app.models import AgentService, Issue, IssueThread

    network = workspace["id"]
    email, _, headers, _ = room_identities
    db.get(WorkspaceMember, (network, "agent-alpha")).owner_email = email
    if parent == "agent_services":
        db.add(AgentService(id="service-probe", workspace_id=network, agent_name="agent-alpha",
                            name="Probe", owner_email=email))
    if parent == "issues":
        db.add(Issue(id="issue-probe", workspace_id=network, title="Probe", created_by=f"human:{email}",
                     participants=[{"source": "openagents:agent-alpha", "name": "agent-alpha"}]))
    db.commit()
    if parent == "issues":
        authorization = iter((True, False))
        monkeypatch.setattr("app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.event_write_allowed",
                            lambda self: next(authorization))
    else:
        monkeypatch.setattr(f"app.routers.{parent}.try_stage_message_blocking", lambda *args, **kwargs: None)

    if parent == "sharing":
        path = "/v1/agents/agent-alpha/requests"
        body = {"network": network, "content": "Please check", "title": "Sharing kickoff failure probe"}
    elif parent == "agent_services":
        path = f"/v1/services/service-probe/requests?network={network}"
        body = {"content": "Please check"}
    else:
        path = f"/v1/issues/issue-probe/comments?network={network}"
        body = {"content": "@agent-alpha Please check"}
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == status, response.text
    if parent == "issues":
        from tests.test_issue_characterization import DISPATCH_FAILED
        data = response.json()["data"]
        assert data["dispatch_error"] == DISPATCH_FAILED
        assert "channel_name" not in data
    room = created_room_after_failure(network, prefix, title=body.get("title"))
    with SessionLocal() as reader:
        if parent == "agent_services":
            assert room.service_id == "service-probe"
        if parent == "issues":
            linked = reader.scalar(select(IssueThread).where(IssueThread.issue_id == "issue-probe"))
            assert linked.channel_id == room.id
            assert reader.get(Issue, "issue-probe").status == "open"


@pytest.mark.parametrize("workflow", [False, True])
def test_task_parent_preserves_its_earlier_room_after_kickoff_error(
        client, db, workspace, room_identities, monkeypatch, workflow):
    from app.models import KanbanTask, Workflow

    network = workspace["id"]
    if workflow:
        db.add(Workflow(id="workflow-probe", workspace_id=network, name="Probe", created_by="human:user",
                        steps=[{"id": "check", "name": "Check", "instruction": "Check", "assignee": {
                            "kind": "agent", "agent": "agent-alpha",
                        }}]))
        db.commit()
    owner, _, headers, _ = room_identities
    headers = {**headers, "X-Workspace-Token": workspace["token"]}
    task = client.post("/v1/tasks", headers=headers, json={
        "network": network, "title": "Probe task", "assignee": "agent-alpha",
        "workflow_id": "workflow-probe" if workflow else None,
    }).json()["data"]

    def fail_kickoff(*args, **kwargs):
        raise RuntimeError("kickoff unavailable")

    point = "app.services.workflow.resume_or_restart" if workflow else "app.routers.tasks.try_stage_message_blocking"
    monkeypatch.setattr(point, fail_kickoff)
    with pytest.raises(RuntimeError, match="kickoff unavailable"):
        client.post(f"/v1/tasks/{task['id']}/assign", headers=headers, json={
            "network": network, "source": f"human:{owner}",
        })
    room = created_room_after_failure(network, f"task:{task['id']}")
    with SessionLocal() as reader:
        assert reader.get(KanbanTask, task["id"]).channel_name is None
        assert reader.get(ChannelMember, (room.id, "agent-alpha")) is not None


def test_owner_can_transfer_on_a_sign_in_only_workspace_without_a_transfer_event(client, db, workspace, room_identities):
    _, member, headers, _ = room_identities
    made = post_room_event(client, workspace, headers, "create", {"name": "no-trusted-token"})
    room_id = made.json()["data"]["metadata"]["channel_id"]
    ws = db.get(Workspace, workspace["id"])
    ws.password_hash = None
    ws.require_login = True
    db.commit()
    response = client.patch("/v1/channels/no-trusted-token", headers=headers, json={
        "network": workspace["id"], "owner_email": member,
    })
    assert response.status_code == 200 and response.json()["data"]["changed"] == {"owner_email": member}
    with SessionLocal() as reader:
        assert reader.get(Channel, room_id).owner_email == member
        assert reader.scalar(select(EventRecord.id).where(
            EventRecord.target == "channel/no-trusted-token", EventRecord.type == "network.channel.transfer",
        )) is None
