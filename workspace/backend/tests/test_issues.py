"""Only mentions of agents on an issue dispatch work."""

from unittest.mock import patch, AsyncMock

import pytest
from sqlalchemy import func, select

from app.models import Channel, EventRecord, WorkspaceMember
from tests.characterization_helpers import sign_in  # noqa: F401


@pytest.fixture(autouse=True)
def cloud_dispatch():
    with patch("app.services.cloud_agent.invoke_cloud_agents", new_callable=AsyncMock) as invoke:
        yield invoke


def add_agents(client, ws, issue, names=("agent-alpha",)):
    response = client.post(path(ws, f"/{issue['id']}/participants"), headers=headers(ws),
                           json={"participants": [{"kind": "agent", "id": name} for name in names]})
    assert response.status_code == 200, response.text


def request_work(client, ws, issue, names=("agent-alpha",), instruction="Investigate", source="human:alice"):
    add_agents(client, ws, issue, names)
    return client.post(path(ws, f"/{issue['id']}/comments"), headers=headers(ws),
                       json={"content": " ".join("@" + n for n in names) + " " + instruction, "source": source})


def headers(ws):
    return {"X-Workspace-Token": ws["token"]}


def path(ws, suffix=""):
    return f"/v1/issues{suffix}?network={ws['id']}"


def create(client, ws, **kwargs):
    response = client.post(
        path(ws),
        headers=headers(ws),
        json={
            "title": "Improve onboarding",
            "description": "People cannot find their first step.",
            "source": "human:alice",
            **kwargs,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def detail(client, ws, issue):
    response = client.get(path(ws, f"/{issue['id']}"), headers=headers(ws))
    assert response.status_code == 200, response.text
    return response.json()["data"]


# ── Permission model: private threads never show through an issue ─────────────

@pytest.fixture
def two_members(db, workspace, monkeypatch):
    from app import access
    from app.models import User, WorkspaceMembership

    mapping = {}
    for name in ("ann", "ben"):
        email = f"{name}@acme.test"
        user = User(email=email, display_name=name.capitalize())
        db.add(user)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=workspace["id"], user_id=user.id, role="member"))
        mapping[name] = {"provider": "firebase", "email": email, "firebase_uid": email,
                         "apple_sub": None, "display_name": name.capitalize()}
    db.commit()
    monkeypatch.setattr(access, "verify_identity_claims", lambda tok: mapping.get(tok))
    return mapping


def _bearer(name):
    return {"Authorization": f"Bearer {name}"}


@pytest.mark.smoke
def test_private_linked_thread_is_hidden_from_non_participants(client, workspace, db, sign_in, cloud_dispatch):
    """Access still reads real private rooms outside the issue list's bound port."""
    from app.models import ChannelMember, Issue, IssueThread
    from tests.test_bot_tools import _team

    ann = sign_in(workspace, "ann")
    ben = sign_in(workspace, "ben")
    r = client.post("/v1/events", json={
        "type": "network.channel.create", "source": "human:ann", "target": "core",
        "network": workspace["id"],
        "payload": {"name": "ann-private", "title": "Ann private", "visibility": "private",
                    "sender_email": "ann@issue.test", "participants": ["agent-alpha"]},
    }, headers=ann)
    assert r.status_code == 200, r.text
    db.add(EventRecord(
        id="evt-private-reply", network_id=workspace["id"], type="workspace.message.posted",
        source="openagents:agent-alpha", target="channel/ann-private",
        payload={"content": "secret result", "message_type": "chat"}, timestamp=10**13,
    ))
    db.commit()

    issue = create(client, workspace)
    # Ben cannot link a private thread he is not in (it looks like it does not exist).
    r = client.post(path(workspace, f"/{issue['id']}/links"), headers=ben,
                    json={"channel_name": "ann-private"})
    assert r.status_code == 404
    # Ann can.
    r = client.post(path(workspace, f"/{issue['id']}/links"), headers=ann,
                    json={"channel_name": "ann-private"})
    assert r.status_code == 200, r.text

    ann_view = client.get(path(workspace, f"/{issue['id']}"), headers=ann).json()["data"]
    assert [t["channel_name"] for t in ann_view["threads"]] == ["ann-private"]
    assert ann_view["threads"][0]["latest_reply"]["content"] == "secret result"
    assert any(c["content"] == "secret result" and c["kind"] == "result" for c in ann_view["comments"])

    ben_view = client.get(path(workspace, f"/{issue['id']}"), headers=ben).json()["data"]
    assert ben_view["threads"] == []
    ann_list = client.get(path(workspace), headers=ann).json()["data"]["issues"]
    ben_list = client.get(path(workspace), headers=ben).json()["data"]["issues"]
    assert next(i for i in ann_list if i["id"] == issue["id"])["linked_channels"] == ["ann-private"]
    assert next(i for i in ben_list if i["id"] == issue["id"])["linked_channels"] == []
    assert not any(c["content"] == "secret result" for c in ben_view["comments"])

    before = len(ben_view['comments'])
    r = client.post(path(workspace, f"/{issue['id']}/comments"), headers=ben,
                    json={"content": "@agent-alpha continue", "reply_to_event_id": "evt-private-reply"})
    assert r.status_code == 404
    assert len(client.get(path(workspace, f"/{issue['id']}"), headers=ben).json()['data']['comments']) == before

    # Ben cannot share the private reply into the discussion either.
    r = client.post(path(workspace, f"/{issue['id']}/comments"), headers=ben,
                    json={"content": "", "source_event_id": "evt-private-reply", "source": "human:ben"})
    assert r.status_code == 404

    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta", status="online"))
    db.commit()
    kickoff = request_work(client, workspace, issue, names=("agent-beta",))
    assert kickoff.status_code == 200, kickoff.text
    assert kickoff.json()["data"]["channel_name"].startswith("issue-work-")
    posted = cloud_dispatch.call_args.args[1]
    assert posted["metadata"]["target_agents"] == ["agent-beta"]
    assert "secret result" not in posted["payload"]["content"]

    connector = _team(db, workspace)
    r = client.post("/v1/bot-tools/agent", params={"network": workspace["id"]}, headers=headers(workspace), json={
        "tool": "workspace_create_issue", "args": {"title": "Connector issue"},
        "agent_name": connector.agent_name, "channel": "ann-private",
    })
    assert r.status_code == 200 and r.json()["data"]["ok"] is True
    linked = db.execute(select(Issue, Channel).join(IssueThread, IssueThread.issue_id == Issue.id)
                        .join(Channel, IssueThread.channel_id == Channel.id)
                        .where(Issue.workspace_id == workspace["id"], Issue.title == "Connector issue")).one()
    assert linked.Channel.name == "ann-private"
    assert db.get(ChannelMember, (linked.Channel.id, connector.agent_name)) is None


@pytest.mark.smoke
def test_mentioned_service_still_waits_for_reviewer(client, workspace, db, two_members, cloud_dispatch):
    from app.models import ApprovalRequest
    agent = db.get(WorkspaceMember, (workspace["id"], "agent-alpha"))
    agent.request_approver_email = "ann@acme.test"
    db.commit()
    issue = create(client, workspace)
    response = request_work(client, workspace, issue)
    assert response.status_code == 200 and not response.json()["data"].get("dispatch_error"), response.text
    approval = db.execute(select(ApprovalRequest).where(ApprovalRequest.kind == "service_request")).scalar_one()
    assert approval.status == "pending" and approval.assignee_email == "ann@acme.test"
    assert cloud_dispatch.call_args.args[1]["metadata"]["target_agents"] == ["__no_response__"]


def seed_issue_context(db, workspace, owner="human:ann@acme.test"):
    from app.models import KnowledgeEntry, FileRecord
    entry = KnowledgeEntry(workspace_id=workspace['id'], slug='issue-context', title='Support guide',
                           created_by=owner, owner=owner, visibility='private')
    file = FileRecord(workspace_id=workspace['id'], filename='evidence.txt', content_type='text/plain',
                      size=12, storage_key='test/evidence.txt', uploaded_by=owner, owner=owner, visibility='private')
    db.add_all([entry, file])
    db.commit()
    return entry, file


@pytest.mark.smoke
def test_create_human_assigned_issue_preserves_context(client, workspace, db, two_members):
    from app.models import KanbanTask
    agent = db.get(WorkspaceMember, (workspace['id'], 'agent-alpha'))
    agent.owner_email = 'ann@acme.test'
    entry, file = seed_issue_context(db, workspace)
    before = db.scalar(select(func.count()).select_from(Channel))
    with patch('app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.stage_room') as emit, patch('app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.stage_post', emit):
        response = client.post(path(workspace), headers=_bearer('ann'), json={
            'title': 'Check evidence', 'source': 'human:spoof', 'assignee': 'human:ben@acme.test',
            'knowledge_ids': [entry.id, entry.id], 'file_ids': [file.id],
        })
        assert response.status_code == 200, response.text
        emit.assert_not_called()
    issue = response.json()['data']
    assert issue['created_by'] == 'human:ann@acme.test'
    assert issue['knowledge_ids'] == [entry.id]
    task = db.scalar(select(KanbanTask).where(KanbanTask.issue_id == issue['id']))
    assert task is None
    assert db.scalar(select(func.count()).select_from(Channel)) == before
    result = client.get(path(workspace, '/' + issue['id']), headers=_bearer('ben')).json()['data']
    assert result['attachments'][0]['filename'] == 'evidence.txt'
    assert result['knowledge'] == []  # Private knowledge is not shared by attaching its reference.
    db.refresh(file)
    assert file.visibility == 'public'


def _signals(client, workspace, auth):
    response = client.get('/v1/notifications', params={'network': workspace['id'], 'kinds': 'dm,mention,issue', 'is_read': 'false'},
                          headers=auth)
    assert response.status_code == 200, response.text
    return response.json()['data']


@pytest.mark.smoke
def test_smoke_issue_mention_stays_in_personal_signals_until_read(client, workspace, sign_in):
    """IssueSignals.mentioned, .activity and .status_changed reach the same personal inbox."""
    ann = sign_in(workspace, "ann")
    ben = sign_in(workspace, "ben")
    response = client.post(path(workspace), headers=ann,
                           json={"title": "Fix login", "description": "Owner: @ben@issue.test"})
    assert response.status_code == 200, response.text
    issue = response.json()["data"]
    assert issue["assignee"] is None
    channel = {"network": workspace["id"], "channel": f"issue:{issue['id']}"}

    signals = _signals(client, workspace, ben)
    assert signals["unread_count"] == 1
    (original,) = signals["notifications"]
    assert (original["kind"], original["channel_name"]) == ("mention", channel["channel"])
    assert client.patch("/v1/notifications/read-channel", params=channel, headers=ben).status_code == 200

    neutral = create(client, workspace)
    assert (neutral["created_by"], neutral["description"], neutral["assignee"]) == (
        "human:alice", "People cannot find their first step.", None,
    )
    channel["channel"] = f"issue:{neutral['id']}"
    assert client.post(path(workspace, f"/{neutral['id']}/comments"), headers=ann,
                       json={"content": "@ben@issue.test can you take a look? `@ann@issue.test`"}).status_code == 200
    signals = _signals(client, workspace, ben)
    assert signals["unread_count"] == 1
    (mention,) = signals["notifications"]
    assert (mention["kind"], mention["title"]) == ("mention", "Ann mentioned you in Improve onboarding")
    assert mention["channel_name"] == channel["channel"]
    assert "can you take a look?" in mention["message"]
    assert _signals(client, workspace, ann)["unread_count"] == 0
    inbox = client.get("/v1/notifications", params={"network": workspace["id"]}, headers=ben)
    assert inbox.status_code == 200, inbox.text
    assert inbox.json()["data"]["unread_count"] == 0
    assert inbox.json()["data"]["notifications"] == []
    assert client.patch("/v1/notifications/read-channel", params=channel, headers=ben).status_code == 200
    assert _signals(client, workspace, ben)["unread_count"] == 0

    roster = {"participants": [{"kind": "human", "id": "ben@issue.test"}]}
    for _ in range(2):
        assert client.post(path(workspace, f"/{neutral['id']}/participants"), headers=ann, json=roster).status_code == 200
        inbox = _signals(client, workspace, ben)
        (added,) = inbox["notifications"]
        assert (inbox["unread_count"], added["channel_name"], added["kind"], added["title"]) == (
            1, channel["channel"], "issue", "Ann added you to Improve onboarding",
        )
    assert client.patch("/v1/notifications/read-channel", params=channel, headers=ben).status_code == 200

    response = client.post(path(workspace), headers=ann,
                           json={"title": "Fix login", "assignee": "human:ben@issue.test"})
    assert response.status_code == 200, response.text
    assigned = response.json()["data"]
    channel["channel"] = f"issue:{assigned['id']}"
    issue_url = path(workspace, f"/{assigned['id']}")
    (assignment_notice,) = _signals(client, workspace, ben)["notifications"]
    assert (assignment_notice["kind"], assignment_notice["channel_name"]) == ("issue", channel["channel"])
    assert assignment_notice["title"] == "Ann assigned you Fix login"
    assert client.patch("/v1/notifications/read-channel", params=channel, headers=ben).status_code == 200
    assert client.post(path(workspace, f"/{assigned['id']}/comments"), headers=ann,
                       json={"content": "First pass done"}).status_code == 200
    (comment_notice,) = _signals(client, workspace, ben)["notifications"]
    assert comment_notice["title"] == "Ann commented on Fix login"
    assert client.patch(issue_url, headers=ann, json={"status": "paused"}).status_code == 200
    (status_notice,) = _signals(client, workspace, ben)["notifications"]
    assert status_notice["kind"] == "issue"
    assert status_notice["id"] == comment_notice["id"]
    assert status_notice["title"] == "Ann updated Fix login"
    assert _signals(client, workspace, ann)["unread_count"] == 0
    assert client.patch("/v1/notifications/read-channel", params=channel, headers=ben).status_code == 200
    assert _signals(client, workspace, ben)["unread_count"] == 0
    assert client.post(path(workspace, f"/{assigned['id']}/comments"), headers=ben, json={"content": "On it"}).status_code == 200
    (reply_notice,) = _signals(client, workspace, ann)["notifications"]
    assert reply_notice["title"] == "Ben commented on Fix login"



def test_remove_inferred_agent_prevents_future_mentions_and_readd_restores(client, workspace, db):
    issue = create(client, workspace, channel_name=workspace["channel"]["name"])
    before = detail(client, workspace, issue)
    assert any(p["source"] == "openagents:agent-alpha" for p in before["participants"])
    url = path(workspace, f"/{issue['id']}/participants/remove")
    assert client.post(url, headers=headers(workspace), json={"kind": "agent", "id": "agent-alpha"}).status_code == 200
    after = detail(client, workspace, issue)
    assert all(p["source"] != "openagents:agent-alpha" for p in after["participants"])
    assert after["threads"] == before["threads"]
    with patch("app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.stage_room") as emit, patch("app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.stage_post", emit):
        client.post(path(workspace, f"/{issue['id']}/comments"), headers=headers(workspace), json={"content": "@agent-alpha wait"})
        emit.assert_not_called()
    response = request_work(client, workspace, issue)
    assert response.status_code == 200 and response.json()["data"].get("channel_name"), response.text
    assert any(p["source"] == "openagents:agent-alpha" for p in detail(client, workspace, issue)["participants"])


def seed_reply(
    db, ws, event_id, source="openagents:agent-alpha", message_type="chat", timestamp=1
):
    db.add(
        EventRecord(
            id=event_id,
            network_id=ws["id"],
            type="workspace.message.posted",
            source=source,
            target=f"channel/{ws['channel']['name']}",
            payload={"content": "Here are my findings.", "message_type": message_type},
            timestamp=timestamp,
        )
    )
    db.commit()
