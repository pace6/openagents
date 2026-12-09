"""Room recipient choices at the real HTTP and model transaction boundaries."""

import json

import httpx
import pytest
from openai import OpenAI
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import cache
from app.config import config
from app.models import (
    ApprovalRequest, Channel, ChannelAgentSharing, ChannelHumanMember, ChannelMember, EventRecord, Workspace,
    WorkspaceMember,
)
from app.services import agent_stream, router_model
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.postgres_helpers import worker_pg  # noqa: F401


POSTED = "workspace.message.posted"
AUTHOR = "sender@issue.test"
OTHER_OWNER = "other-owner@issue.test"
TEXT = "Review the deployment plan"


@pytest.fixture
def routing_room(db, sign_in):
    workspace = Workspace(name="Recipient parity", password_hash="routing-parity-token")
    db.add(workspace)
    db.flush()
    room = Channel(workspace_id=workspace.id, name="routing-parity", title="Deployment review", visibility="private",
                   owner_email=AUTHOR)
    db.add(room)
    db.add_all([WorkspaceMember(workspace_id=workspace.id, agent_name=agent, owner_email=AUTHOR, status="online")
                for agent in ("alpha", "beta")])
    db.flush()
    db.add_all([ChannelMember(channel_id=room.id, agent_name=agent) for agent in ("alpha", "beta")])
    db.add(ChannelHumanMember(channel_id=room.id, user_email=AUTHOR))
    db.commit()
    return workspace.id, room.id, f"channel/{room.name}", sign_in({"id": workspace.id}, "sender")


def _post(client, workspace_id, target, auth, text=TEXT):
    return client.post("/v1/events", headers=auth, json={"network": workspace_id, "type": POSTED,
                       "source": f"human:{AUTHOR}", "target": target, "payload": {"content": text}})


def _messages(workspace_id, target):
    return select(EventRecord).where(EventRecord.network_id == workspace_id, EventRecord.target == target,
                                     EventRecord.type == POSTED)


@pytest.fixture
def model(monkeypatch):
    for key, value in (("ROUTER_LLM_ENABLED", True), ("ROUTER_LLM_PROVIDER", "openai"),
                       ("ROUTER_LLM_MODEL", "router-test"), ("ROUTER_LLM_API_KEY", "router-test-key"),
                       ("MESSAGE_ROUTER_MODEL", "")):
        monkeypatch.setattr(config, key, value)
    clients = []

    def use(transport):
        client = OpenAI(api_key="router-test-key", base_url="https://router.test/v1", max_retries=0,
                        http_client=httpx.Client(transport=httpx.MockTransport(transport)))
        clients.append(client)
        monkeypatch.setattr(router_model, "_llm_client", client)
        monkeypatch.setattr(router_model, "_llm_provider", "openai")

    yield use
    for client in clients:
        client.close()


def test_room_http_keeps_missing_targets_distinct_from_no_response_but_poll_excludes_both(
    db, worker_pg, routing_room, client,
):
    """characterization; split in P2–P4"""
    workspace_id, room_id, target, auth = routing_room
    db.get(Channel, room_id).response_mode = "passive"
    db.commit()

    absent = saved(_post(client, workspace_id, "channel/missing", auth, "Ordinary chat"))
    quiet = saved(_post(client, workspace_id, target, auth, "Ordinary chat"))
    addressed = saved(_post(client, workspace_id, target, auth, "Please ask @alpha"))

    with Session(worker_pg) as reader:
        assert "target_agents" not in reader.get(EventRecord, absent["id"]).metadata_
        assert reader.get(EventRecord, quiet["id"]).metadata_["target_agents"] == ["__no_response__"]
    inbox = saved(client.get("/v1/events", headers={"X-Workspace-Token": "routing-parity-token"}, params={
        "network": workspace_id, "type": POSTED, "target_agents": "alpha",
    }))["events"]
    assert [event["id"] for event in inbox] == [addressed["id"]]


def test_indented_mention_inside_an_html_pre_block_stays_quiet(db, worker_pg, routing_room, client):
    """characterization; split in P2–P4"""
    workspace_id, room_id, target, auth = routing_room
    db.get(Channel, room_id).response_mode = "passive"
    db.commit()
    content = "<pre>\n\n    @beta\n\n</pre>"

    receipt = saved(_post(client, workspace_id, target, auth, content))

    with Session(worker_pg) as reader:
        row, = reader.scalars(_messages(workspace_id, target))
        assert (row.id, row.payload["content"], row.metadata_["target_agents"]) == (
            receipt["id"], content, ["__no_response__"],
        )


def test_post_and_approval_card_are_committed_before_the_agent_hint(
    db, worker_pg, routing_room, client, monkeypatch,
):
    """characterization; split in P2–P4"""
    workspace_id, room_id, target, auth = routing_room
    db.get(WorkspaceMember, (workspace_id, "beta")).owner_email = OTHER_OWNER
    db.add(ChannelHumanMember(channel_id=room_id, user_email=OTHER_OWNER))
    db.add(ChannelAgentSharing(channel_id=room_id, owner_email=OTHER_OWNER, mode="approval"))
    db.commit()
    snapshots = []

    def publish(topic, data):
        if topic == agent_stream.wake_channel(workspace_id):
            with Session(worker_pg) as reader:
                posts = {row.id: row.metadata_["target_agents"] for row in reader.scalars(_messages(workspace_id, target))}
                approvals = [(row.policy_requirements["trigger_event_id"], row.request_event_id, row.status)
                             for row in reader.scalars(select(ApprovalRequest).where(
                                 ApprovalRequest.workspace_id == workspace_id))]
                snapshots.append((json.loads(data), posts, approvals))

    monkeypatch.setattr(cache, "publish_event", publish)
    original = saved(_post(client, workspace_id, target, auth, "@alpha @beta Review the deployment plan"))

    assert original["metadata"]["target_agents"] == ["alpha"]
    with Session(worker_pg) as reader:
        held = reader.scalars(select(ApprovalRequest).where(ApprovalRequest.workspace_id == workspace_id)).one()
        card = reader.get(EventRecord, held.request_event_id)
        assert card.payload["message_type"] == "approval"
        assert held.assignee_email == OTHER_OWNER
        assert snapshots == [({"m": [f"human:{AUTHOR}"]}, {original["id"]: ["alpha"], card.id: ["__no_response__"]},
                              [(original["id"], card.id, "pending")])]


def test_completion_validates_current_work_after_the_model_and_publishes_committed_rows(
    db, worker_pg, routing_room, client, model, monkeypatch,
):
    """characterization; split in P2–P4"""
    workspace_id, room_id, target, auth = routing_room
    monkeypatch.setattr(config, "COMPLETION_ROUTING_ENABLED", True)
    db.get(WorkspaceMember, (workspace_id, "beta")).owner_email = OTHER_OWNER
    db.add(ChannelHumanMember(channel_id=room_id, user_email=OTHER_OWNER))
    db.add(ChannelAgentSharing(channel_id=room_id, owner_email=OTHER_OWNER, mode="yes"))
    db.commit()
    root = saved(_post(client, workspace_id, target, auth, "@alpha review the deployment plan"))
    assert root["metadata"]["target_agents"] == ["alpha"]
    result_text = "The deployment plan is ready for review"
    commits = []
    at_model = []

    def publish(topic, data):
        event = json.loads(data)
        if topic == f"ws:{workspace_id}:events" and event.get("source") == "openagents:alpha":
            with Session(worker_pg) as reader:
                row = reader.get(EventRecord, event["id"])
                commits.append((event["id"], row.metadata_ if row else None))

    def transport(request):
        assert request.url.path == "/v1/chat/completions"
        assert "beta" in request.content.decode()
        with Session(worker_pg) as session:
            reply, = session.scalars(_messages(workspace_id, target).where(EventRecord.source == "openagents:alpha"))
            at_model.append(reply.id)
            assert reply.metadata_["target_agents"] == ["__no_response__"]
            assert "orchestration" not in reply.metadata_
        choice = json.dumps({"action": "next", "agent": "beta", "task": "Check the rollout plan",
                             "human_input_required": False})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": choice}}]})

    monkeypatch.setattr(cache, "publish_event", publish)
    model(transport)
    receipt = saved(client.post("/v1/events", headers={"X-Workspace-Token": "routing-parity-token"}, json={
        "network": workspace_id, "type": POSTED, "source": "openagents:alpha", "target": target,
        "payload": {"content": result_text}, "metadata": {"status_kind": "completed", "in_reply_to": root["id"]},
    }))
    assert at_model == [receipt["id"]]
    with Session(worker_pg) as reader:
        answer = reader.get(EventRecord, receipt["id"])
        assert answer.payload["content"] == result_text
        assert answer.metadata_["target_agents"] == ["__no_response__"]
        assert answer.metadata_["orchestration"]["root_id"] == root["id"]
        assert commits[0][0] == answer.id and "orchestration" not in commits[0][1]
        assert commits[1] == (answer.id, answer.metadata_)
        state = reader.get(EventRecord, root["id"]).metadata_["orchestration_state"]
        assert state["consumed"] == [f"{root['id']}:alpha"]
        copies = reader.scalars(_messages(workspace_id, target).where(
            EventRecord.metadata_["routing_assignment"]["message_id"].as_string() == answer.id)).all()
        copy, = copies
        assert answer.metadata_["orchestration"]["action"] == "next"
        assert copy.metadata_["target_agents"] == ["beta"]
        assert copy.timestamp > answer.timestamp
        assert state["expected_event_id"] == copy.id
        assert commits[2:] == [(copy.id, copy.metadata_)]
