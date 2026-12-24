"""DELETE /v1/events/{id}: a bot's owner deletes what their bot posted in a room."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select

from app.business.approvals import ApprovalWithdrawals
from app.models import ApprovalRequest, Channel, ChannelMember, EventRecord, WorkspaceMember
from tests.approval_helpers import ask, decide
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401


@pytest.fixture
def owner(db, workspace, sign_in):  # noqa: F811
    headers = sign_in(workspace, "bot-owner")
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).owner_email = "bot-owner@issue.test"
    db.commit()
    return headers


def say(client, workspace, target, content="secret words"):
    return saved(client.post("/v1/events", headers=machine(workspace), json={
        "network": workspace["id"], "type": "workspace.message.posted", "source": "openagents:agent-alpha",
        "target": target, "payload": {"content": content, "message_type": "chat"},
    }))["id"]


def delete(client, workspace, message, headers):
    return client.delete(f"/v1/events/{message}", params={"network": workspace["id"]}, headers=headers)


def test_the_owner_deletes_and_nobody_else_does(client, db, workspace, owner, sign_in):  # noqa: F811
    room = f"channel/{workspace['channel']['name']}"
    message = say(client, workspace, room)
    assert delete(client, workspace, message, sign_in(workspace, "colleague")).status_code == 403
    assert delete(client, workspace, message, machine(workspace)).status_code == 403

    assert saved(delete(client, workspace, message, owner)) == {"message_id": message, "deleted": True}
    assert saved(delete(client, workspace, message, owner)) == {"message_id": message, "deleted": True}

    page = client.get("/v1/events", params={"network": workspace["id"], "channel": workspace["channel"]["name"]},
                      headers=owner)
    assert "secret words" not in page.text
    shown = {event["id"]: event for event in saved(page)["events"]}
    assert shown[message]["metadata"]["recalled"] is True
    notices = [event for event in shown.values() if event["type"] == "workspace.message.recalled"]
    assert [notice["payload"]["recalled_message_id"] for notice in notices] == [message]


def test_a_direct_chat_is_refused(client, db, workspace, owner):
    message = say(client, workspace, "human:bot-owner@issue.test")
    assert delete(client, workspace, message, owner).status_code == 409
    assert db.get(EventRecord, message).payload["content"] == "secret words"


def test_deleting_a_waiting_card_ends_its_request_and_tells_the_bot(client, db, workspace, owner):
    approval = saved(ask(client, workspace))
    row = db.get(ApprovalRequest, approval["id"])
    assert row.status == "pending"

    assert delete(client, workspace, row.request_event_id, owner).status_code == 200

    db.expire_all()
    assert (row.status, row.resolved_by) == ("expired", "system")
    assert decide(client, workspace, row.id, owner).status_code == 400
    told = db.query(EventRecord).filter(EventRecord.source == "system:approvals").one()
    assert told.metadata_["target_agents"] == ["agent-alpha"]
    assert "Send the report" not in told.payload["content"]
    assert "Send the report" not in str(db.get(EventRecord, row.request_event_id).payload)


def test_a_bot_whose_requests_need_approval_is_told_without_a_new_request(client, db, workspace, owner):
    approval = saved(ask(client, workspace))
    db.get(WorkspaceMember, (workspace["id"], "agent-alpha")).request_approver_email = "gate@issue.test"
    db.commit()
    assert delete(client, workspace, approval["request_event_id"], owner).status_code == 200
    db.expire_all()
    assert [(row.id, row.status) for row in db.scalars(select(ApprovalRequest))] == [(approval["id"], "expired")]
    told = db.scalars(select(EventRecord).where(EventRecord.source == "system:approvals")).one()
    assert told.metadata_["target_agents"] == ["agent-alpha"]


def test_a_deleted_card_ends_the_votes_already_shown(client, db, workspace, owner):
    approval = saved(ask(client, workspace, details="secret details"))
    assert delete(client, workspace, approval["request_event_id"], owner).status_code == 200
    told = db.scalars(select(EventRecord).where(EventRecord.source == "system:approvals")).one()
    record = told.payload["approval"]
    assert (record["id"], record["status"], record["action"], record["details"]) == (
        approval["id"], "expired", "", None)
    assert record["policy_requirements"] is None and "Send the report" not in str(told.payload)


@pytest.fixture
def held(client, db, workspace, owner):
    """The message to beta, held for beta's reviewer, and its request."""
    room = db.scalars(select(Channel).where(
        Channel.workspace_id == workspace["id"], Channel.name == workspace["channel"]["name"])).one()
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="beta", role="member", status="online",
                           owner_email="gate@issue.test", request_approver_email="gate@issue.test", visibility="team"))
    db.add(ChannelMember(channel_id=room.id, agent_name="beta"))
    db.commit()
    message = saved(client.post("/v1/events", headers=machine(workspace), json={
        "network": workspace["id"], "type": "workspace.message.posted", "source": "openagents:agent-alpha",
        "target": f"channel/{room.name}", "metadata": {"target_agents": ["beta"]},
        "payload": {"content": "@beta do the secret task", "message_type": "chat", "mentions": ["beta"]},
    }))["id"]
    db.expire_all()
    request = db.scalars(select(ApprovalRequest)).one()
    assert (request.requested_by, request.status) == ("beta", "pending")
    return message, request


@pytest.mark.parametrize("deleted", ["card", "message"])
def test_deleting_held_work_or_its_card_ends_the_request_and_wakes_nobody(client, db, workspace, owner, held, deleted):
    message, request = held
    card = request.request_event_id
    assert delete(client, workspace, message if deleted == "message" else card, owner).status_code == 200

    db.expire_all()
    assert db.scalars(select(ApprovalRequest)).one().status == "expired"
    told = db.scalars(select(EventRecord).where(EventRecord.source == "system:approvals")).one()
    assert told.metadata_["target_agents"] == ["__no_response__"]
    assert told.payload["mentions"] == [] and "secret task" not in str(told.payload)
    assert db.get(EventRecord, card).metadata_["recalled"] is True
    page = client.get("/v1/events", params={"network": workspace["id"], "channel": workspace["channel"]["name"]},
                      headers=owner)
    assert ("secret task" in page.text) is (deleted == "card")


def test_a_held_message_cannot_be_approved_after_it_is_deleted(client, db, workspace, sign_in, owner, held):  # noqa: F811
    message, request = held
    reviewer = sign_in(workspace, "gate")
    assert delete(client, workspace, message, owner).status_code == 200
    assert decide(client, workspace, request.id, reviewer).status_code == 400


@pytest.mark.postgres  # the approval wakes the agent in a session of its own
def test_an_approval_that_wins_the_race_with_the_delete_counts(client, db, workspace, sign_in, owner, held, monkeypatch):  # noqa: F811
    message, request = held
    request_id, reviewer, find = request.id, sign_in(workspace, "gate"), ApprovalWithdrawals.find_held_cards

    def approve_then(*args):
        found = find(*args)
        with ThreadPoolExecutor(1) as other:
            assert other.submit(decide, client, workspace, request_id, reviewer).result().status_code == 200
        return found

    monkeypatch.setattr(ApprovalWithdrawals, "find_held_cards", approve_then)
    assert delete(client, workspace, message, owner).status_code == 200
    db.expire_all()
    assert db.get(ApprovalRequest, request_id).status == "approved"


@pytest.mark.postgres
def test_a_held_message_deleted_after_the_approval_keeps_the_decision(client, db, workspace, sign_in, owner, held):  # noqa: F811
    message, request = held
    assert decide(client, workspace, request.id, sign_in(workspace, "gate")).status_code == 200
    assert delete(client, workspace, message, owner).status_code == 200
    db.expire_all()
    assert db.scalars(select(ApprovalRequest)).one().status == "approved"


def test_deleting_a_decided_card_keeps_the_decision(client, db, workspace, owner):
    approval = saved(ask(client, workspace))
    assert decide(client, workspace, approval["id"], owner).status_code == 200
    row = db.get(ApprovalRequest, approval["id"])
    assert delete(client, workspace, row.request_event_id, owner).status_code == 200
    db.expire_all()
    assert row.status == "approved"


def test_a_card_that_names_another_request_does_not_end_it(client, db, workspace, owner):
    approval = saved(ask(client, workspace))
    room = f"channel/{workspace['channel']['name']}"
    message = say(client, workspace, room)
    forged = db.get(EventRecord, message)
    forged.payload = {**forged.payload, "message_type": "approval"}
    forged.metadata_ = {**(forged.metadata_ or {}), "approval_id": approval["id"]}
    db.commit()
    assert delete(client, workspace, message, owner).status_code == 200
    db.expire_all()
    assert db.get(ApprovalRequest, approval["id"]).status == "pending"
