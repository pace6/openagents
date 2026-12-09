"""The backend's four full-stack sanity tests: one typical user scenario per core feature.

Each request goes through a production entry with the real Business Logic and the test
database. Every other rule is tested at its tier (unit, adapter or Boundary tests).
"""

import pytest

from app.firebase_auth import mint_workspace_session
from app.models import RoutineRecord
from tests.characterization_helpers import machine, saved, sign_in  # noqa: F401  (fixture)
from tests.scheduler_helpers import committed_messages, delivery, make_due, run_due_pass  # noqa: F401  (fixture)


def test_an_invited_person_signs_in_and_sees_the_workspace_room(client, workspace, sign_in):
    owner = sign_in(workspace, "owner", "owner")
    invite = saved(client.post(f"/v1/workspaces/{workspace['id']}/invites", headers=owner,
                               json={"email": "nina@issue.test", "role": "member"}))
    token = invite["url"].rsplit("/", 1)[1]
    session, _ = mint_workspace_session({"email": "nina@issue.test", "display_name": "Nina", "email_verified": True})
    nina = {"Authorization": f"Bearer {session}"}

    joined = saved(client.post(f"/v1/invites/{token}/accept", headers=nina))

    assert joined["role"] == "member"
    rooms = saved(client.get(f"/v1/discover?network={workspace['id']}", headers=nina))["channels"]
    assert f"channel/{workspace['channel']['name']}" in {room["address"] for room in rooms}


@pytest.mark.postgres  # the bot's inbox filter exists only as PostgreSQL SQL
def test_a_bot_in_a_room_answers_a_persons_message(client, workspace, sign_in, delivery):
    mia = sign_in(workspace, "mia")
    bot = {"X-Workspace-Token": workspace["token"], "X-Agent-Name": "helper"}
    saved(client.post("/v1/join", headers=bot, json={
        "network": workspace["id"], "agent_name": "helper", "agent_type": "claude", "token": workspace["token"]}))
    saved(client.patch(f"/v1/workspaces/{workspace['id']}/members/helper", headers=machine(workspace),
                       json={"owner_email": "mia@issue.test"}))
    saved(client.post("/v1/events", headers=machine(workspace), json={
        "network": workspace["id"], "type": "network.channel.create", "source": "human:mia@issue.test",
        "target": "core", "payload": {"name": "plans", "title": "Plans", "visibility": "public",
                                      "sender_email": "mia@issue.test", "participants": ["helper"]}}))
    saved(client.post("/v1/events", headers=mia, json={
        "network": workspace["id"], "type": "workspace.message.posted", "source": "human:mia@issue.test",
        "target": "channel/plans", "payload": {"content": "Can you summarise the plan?",
                                               "sender_email": "mia@issue.test"}}))
    room = f"/v1/events?network={workspace['id']}&channel=plans&type=workspace.message.posted"

    inbox = saved(client.get(room + "&target_agents=helper", headers=bot))["events"]
    assert [event["payload"]["content"] for event in inbox] == ["Can you summarise the plan?"]
    saved(client.post("/v1/events", headers=bot, json={
        "network": workspace["id"], "type": "workspace.message.posted", "source": "openagents:helper",
        "target": "channel/plans", "payload": {"content": "The plan has three steps."}}))

    seen = saved(client.get(room, headers=mia))["events"]
    assert [(event["source"], event["payload"]["content"]) for event in seen] == [
        ("human:mia@issue.test", "Can you summarise the plan?"), ("openagents:helper", "The plan has three steps.")]


def test_a_person_creates_an_issue_comments_on_it_and_closes_it(client, workspace, sign_in):
    mia = sign_in(workspace, "mia")
    issues = f"/v1/issues?network={workspace['id']}"
    issue = saved(client.post(issues, headers=mia, json={"title": "Fix the login page"}))
    one_issue = f"/v1/issues/{issue['id']}?network={workspace['id']}"

    saved(client.post(f"/v1/issues/{issue['id']}/comments?network={workspace['id']}", headers=mia,
                      json={"content": "The button does nothing on Safari."}))
    saved(client.patch(one_issue, headers=mia, json={"status": "closed"}))

    read = saved(client.get(one_issue, headers=mia))
    assert (read["title"], read["status"]) == ("Fix the login page", "closed")
    assert [comment["content"] for comment in read["comments"]] == [
        "The button does nothing on Safari.", "open → closed"]


@pytest.mark.postgres  # the scheduler's sessions set PostgreSQL transaction timeouts
def test_a_persons_routine_fires_when_due_and_posts_its_message(client, db, workspace, sign_in, delivery):
    mia = sign_in(workspace, "mia")
    routine = saved(client.post("/v1/routines", headers=mia, json={
        "network": workspace["id"], "source": "openagents:agent-alpha", "name": "Queue check",
        "message": "Inspect the queue", "interval_minutes": 60,
    }))
    make_due(db, RoutineRecord, routine["id"], "next_fires_at")

    run_due_pass()

    fired, = committed_messages(db, workspace, "system:routine")
    assert fired.payload["routine_id"] == routine["id"]
    assert 'Routine "Queue check" fired: Inspect the queue' in fired.payload["content"]
