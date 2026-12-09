"""Room recipient choices at the real HTTP and model transaction boundaries."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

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


def _pick(agent):
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": f"next:{agent}"}}]})


@pytest.mark.parametrize("competing_action", ["recall", "reassign"])
def test_deferred_choice_applies_after_a_competing_signed_request(
    routing_room, worker_pg, client, model, competing_action,
):
    """characterization; split in P2–P4"""
    workspace_id, _, target, auth = routing_room
    asked = Event()
    release = Event()

    def transport(request):
        assert request.url.path == "/v1/chat/completions"
        asked.set()
        if not release.wait(8):
            raise TimeoutError("Test did not release the deferred routing model")
        return _pick("alpha")

    model(transport)
    with ThreadPoolExecutor(max_workers=1) as request_worker:
        request = request_worker.submit(_post, client, workspace_id, target, auth)
        try:
            assert asked.wait(8)
            with Session(worker_pg) as reader:
                original = reader.scalars(_messages(workspace_id, target)).one()
                original_id = original.id
                assert original.payload["content"] == TEXT
                assert original.metadata_["target_agents"] == ["__no_response__"]
                assert set(original.metadata_["routing_deferred"]["candidates"]) == {"alpha", "beta"}
            if competing_action == "recall":
                recall = client.post(f"/v1/events/{original_id}/recall", headers=auth, params={"network": workspace_id})
                assert saved(recall) == {"message_id": original_id, "recalled": True}
            else:
                choice = client.post(f"/v1/events/{original_id}/routing", headers=auth,
                                     params={"network": workspace_id}, json={"agent": "beta", "reclassify": True})
                manual = saved(choice)
                assert manual["status"] == "assigned" and manual["agent"] == "beta"
            with Session(worker_pg) as reader:
                if competing_action == "recall":
                    assert reader.get(EventRecord, original_id).payload["content"] == ""
                else:
                    assert reader.get(EventRecord, manual["assignment_event_id"]).metadata_["target_agents"] == ["beta"]
            assert not request.done()
        finally:
            release.set()
        assert saved(request.result(timeout=8))["id"] == original_id

    with Session(worker_pg) as reader:
        original = reader.get(EventRecord, original_id)
        assert "routing_deferred" not in original.metadata_
        assignments = reader.scalars(_messages(workspace_id, target).where(
            EventRecord.metadata_["routing_assignment"]["message_id"].as_string() == original_id)).all()
        if competing_action == "recall":
            assert original.metadata_["recalled"] is True
            assert "routing_decision" not in original.metadata_
            assert assignments == []
        else:
            # Reassign leaves the pending marker, so both the manual and model assignment survive.
            assert original.metadata_["routing_choice"] == manual
            assert original.metadata_["routing_decision"] == "assign"
            assert {tuple(row.metadata_["target_agents"]) for row in assignments} == {("alpha",), ("beta",)}
            assert len(assignments) == 2


def test_inline_model_precedes_the_post_and_its_target_is_checked_again(
    db, worker_pg, routing_room, client, model, monkeypatch,
):
    """characterization; split in P2–P4"""
    workspace_id, room_id, target, auth = routing_room
    db.get(Channel, room_id).director_email = OTHER_OWNER
    db.get(WorkspaceMember, (workspace_id, "beta")).owner_email = OTHER_OWNER
    db.add(ChannelHumanMember(channel_id=room_id, user_email=OTHER_OWNER))
    db.add(ChannelAgentSharing(channel_id=room_id, owner_email=OTHER_OWNER, mode="yes"))
    db.commit()
    published = []
    observed = []

    def publish(topic, data):
        event = json.loads(data)
        if topic == f"ws:{workspace_id}:events" and event.get("target") == target:
            with Session(worker_pg) as reader:
                committed = reader.get(EventRecord, event["id"])
                published.append((event["id"], committed.metadata_["target_agents"] if committed else None))

    monkeypatch.setattr(cache, "publish_event", publish)

    def transport(request):
        assert request.url.path == "/v1/chat/completions"
        assert "beta" in request.content.decode()
        with Session(worker_pg) as writer:
            assert writer.scalars(_messages(workspace_id, target)).all() == []
            writer.delete(writer.get(ChannelAgentSharing, (room_id, OTHER_OWNER)))
            writer.commit()
        observed.append(request.url.path)
        return _pick("beta")

    model(transport)
    original = saved(_post(client, workspace_id, target, auth))
    assert observed == ["/v1/chat/completions"]
    assert original["metadata"]["from_non_director"] is True
    assert original["metadata"]["target_agents"] == ["__no_response__"]
    with Session(worker_pg) as reader:
        rows = reader.scalars(_messages(workspace_id, target)).all()
        post, = [row for row in rows if row.id == original["id"]]
        notice, = [row for row in rows if row.id != post.id]
        assert post.payload["content"] == TEXT
        assert post.metadata_["target_agents"] == ["__no_response__"]
        assert notice.metadata_["system_notice"] == "agent_access_required"
        assert notice.metadata_["target_agents"] == ["__no_response__"]
        assert published == [(post.id, ["__no_response__"]), (notice.id, ["__no_response__"])]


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


@pytest.mark.parametrize("change", [None, "rights", "stop", "new_root"])
def test_completion_validates_current_work_after_the_model_and_publishes_committed_rows(
    db, worker_pg, routing_room, client, model, monkeypatch, change,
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
            if change == "rights":
                session.delete(session.get(ChannelAgentSharing, (room_id, OTHER_OWNER)))
                session.commit()
        if change == "stop":
            stop = saved(client.post("/v1/events", headers=auth, json={
                "network": workspace_id, "type": "workspace.agent.control", "source": f"human:{AUTHOR}",
                "target": target, "payload": {"action": "stop", "channel": target.removeprefix("channel/")},
            }))
            with Session(worker_pg) as reader:
                assert reader.get(EventRecord, stop["id"]).payload["action"] == "stop"
        if change == "new_root":
            saved(_post(client, workspace_id, target, auth, "@alpha replace this with the new plan"))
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
        if change is None:
            copy, = copies
            assert answer.metadata_["orchestration"]["action"] == "next"
            assert copy.metadata_["target_agents"] == ["beta"]
            assert copy.timestamp > answer.timestamp
            assert state["expected_event_id"] == copy.id
            assert commits[2:] == [(copy.id, copy.metadata_)]
        else:
            assert copies == [] and len(commits) == 2
            assert answer.metadata_["orchestration"]["action"] == "wait"
            assert state["finished"] is True
            expected = ("Access changed while choosing the next agent." if change == "rights" else
                        "The request was stopped or superseded.")
            assert answer.metadata_["orchestration"]["reason"] == expected
