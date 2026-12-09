"""Approval and public-link commit boundaries through the v80 HTTP routes."""

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.models import (
    ApprovalRequest,
    Channel,
    ChannelHumanMember,
    ChannelMember,
    DeviceToken,
    EventRecord,
    IssueThread,
    KanbanTask,
    NotificationRecord,
    WorkspaceMember,
)
from tests.approval_helpers import ask, decide
from tests.characterization_helpers import join_share_guest, machine, published_share, saved, share_token, sign_in  # noqa: F401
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


def test_deferred_assignment_checks_the_current_workspace_credential(
    client, db, engine, workspace, sign_in, monkeypatch,
):
    from openai import OpenAI

    from app.config import config
    from app.services import router_model

    sender = sign_in(workspace, "sender")
    email = "sender@issue.test"
    ws_id = workspace["id"]
    name = room(db, workspace, "deferred-guard", visibility="private", owner=email)
    channel = db.scalar(select(Channel).where(Channel.workspace_id == ws_id, Channel.name == name))
    db.get(WorkspaceMember, (ws_id, "agent-alpha")).owner_email = email
    db.add_all([
        WorkspaceMember(workspace_id=ws_id, agent_name="agent-beta", status="online", owner_email=email),
        ChannelMember(channel_id=channel.id, agent_name="agent-alpha"),
        ChannelMember(channel_id=channel.id, agent_name="agent-beta"),
        ChannelHumanMember(channel_id=channel.id, user_email=email),
    ])
    db.commit()
    for key, value in (
        ("ROUTER_LLM_ENABLED", True), ("ROUTER_LLM_PROVIDER", "openai"), ("ROUTER_LLM_MODEL", "router-test"),
        ("ROUTER_LLM_API_KEY", "router-test-key"), ("MESSAGE_ROUTER_MODEL", ""),
    ):
        monkeypatch.setattr(config, key, value)

    seen = []

    def transport(request):
        assert request.url.path.endswith("/chat/completions")
        with Session(engine) as reader:
            original, = reader.scalars(select(EventRecord).where(
                EventRecord.target == f"channel/{name}", EventRecord.source == f"human:{email}",
            )).all()
            seen.append(original.id)
            assert set(original.metadata_["routing_deferred"]["candidates"]) == {"agent-alpha", "agent-beta"}
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "next:agent-alpha"}}]})

    with OpenAI(api_key="router-test-key", base_url="https://router.test/v1",
                http_client=httpx.Client(transport=httpx.MockTransport(transport))) as model:
        monkeypatch.setattr(router_model, "_llm_client", model)
        monkeypatch.setattr(router_model, "_llm_provider", "openai")
        posted = saved(client.post("/v1/events", headers=sender, json={
            "network": ws_id, "type": "workspace.message.posted", "source": f"human:{email}",
            "target": f"channel/{name}", "payload": {"content": "Review the report"},
        }))
    assert seen == [posted["id"]]
    with Session(engine) as reader:
        original = reader.get(EventRecord, posted["id"])
        assert "routing_deferred" not in original.metadata_
        assert original.metadata_["routing_decision"] == "assign"
        assert original.metadata_["target_agents"] == ["__no_response__"]
        assignments = reader.scalars(select(EventRecord).where(
            EventRecord.metadata_["routing_assignment"]["message_id"].as_string() == posted["id"],
        )).all()
        assignment, = assignments
        assert assignment.metadata_["target_agents"] == ["agent-alpha"]


def test_guest_share_notification_push_keeps_its_own_link(
    client, db, engine, workspace, sign_in, monkeypatch, drain_workspace_executors,
):
    """Smoke: NotificationWrites.insert, NotificationDelivery.schedule and Notifications.locate for Sharing."""
    from app.services import push

    owner = sign_in(workspace, "notice-owner")
    jam = published_share(client, headers=owner)
    target_workspace = jam["workspaceId"]
    room_name = jam["channel"]["name"]
    saved(client.post("/v1/join", json={
        "agent_name": "pr-reviewer", "token": jam["token"], "network": target_workspace,
        "agent_type": "claude", "capabilities": ["guest_turns"],
    }))
    saved(client.patch(f"/v1/guest-links/{jam['link']['id']}?network={target_workspace}",
                       json={"approval_mode": "owner"}, headers=machine(jam)))
    db.add_all([
        DeviceToken(workspace_id=target_workspace, user_email=email, device_type="android", fcm_token=token)
        for email, token in (("notice-owner@issue.test", "owner-device"), ("other@issue.test", "other-device"))
    ])
    db.commit()
    sent = []

    def transport(tokens, alert, data):
        sent.append((set(tokens), data))
        return len(tokens), []

    monkeypatch.setattr(push, "send_push", transport)
    token = share_token(jam)
    guest = join_share_guest(client, token)
    held = saved(client.post(f"/v1/guest-links/public/{token}/messages",
                             headers={"X-Guest-Session": guest["session"]},
                             json={"content": "@pr-reviewer Review the report"}))
    assert held["metadata"]["share_request"]["status"] == "pending"
    with Session(engine) as reader:
        notice_id = reader.scalar(select(NotificationRecord.id).where(
            NotificationRecord.workspace_id == target_workspace, NotificationRecord.kind == "share_request",
        ))
    drain_workspace_executors()
    assert sent == [({"owner-device"}, {
        "reason": "share_request", "channel": room_name, "notification_id": notice_id, "workspace_id": target_workspace,
        "action_ref": "", "event_id": "", "event_type": "workspace.notification", "source": "system:share",
    })]
    detail = saved(client.get(f"/v1/notifications/{notice_id}", headers=machine(jam)))
    assert detail["id"] == notice_id and detail["action_ref"] is None
    assert detail["link_url"] is None
