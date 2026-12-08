"""Only mentions of agents on an issue dispatch work."""

from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Channel, EventRecord, WorkspaceMember
from app.business.room_lifecycle import RoomLifecycleRejected
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.test_issue_characterization import DISPATCH_FAILED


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


@pytest.mark.smoke
def test_workspace_isolation_and_credentials(client, workspace, db):
    """Access and Issues.get reject issue keys from a different authenticated Workspace."""
    from app.models import Issue
    issue = create(client, workspace)
    raw = client.post(
        "/v1/workspaces", json={"name": "Other", "agent_name": "other-agent"}
    ).json()["data"]
    other = {"id": raw["workspaceId"], "token": raw["token"]}
    db.add(Issue(workspace_id=other["id"], number=41, title="Exclusively elsewhere", created_by="human:someone"))
    db.commit()
    assert client.get(path(other, "/41"), headers=headers(other)).status_code == 200
    hidden = client.get(path(workspace, "/41"), headers=headers(workspace))
    assert (hidden.status_code, hidden.json()["detail"]) == (404, "Issue not found")
    assert (
        client.get(path(workspace), headers={"X-Workspace-Token": "wrong"}).status_code
        == 403
    )
    assert (
        client.get(path(other, f"/{issue['id']}"), headers=headers(other)).status_code
        == 404
    )
    assert (
        client.patch(
            path(other, f"/{issue['id']}"),
            json={"status": "closed"},
            headers=headers(other),
        ).status_code
        == 404
    )
    assert (
        client.post(
            path(other, f"/{issue['id']}/comments"),
            json={"content": "no"},
            headers=headers(other),
        ).status_code
        == 404
    )
    roster_change = client.post(
        path(other, f"/{issue['id']}/participants"), headers=headers(other),
        json={"participants": [{"kind": "agent", "id": "agent-alpha"}]},
    )
    assert (roster_change.status_code, roster_change.json()) == (404, {"detail": "Issue not found"})
    assert (
        client.post(
            path(other),
            json={
                "title": "Cross workspace",
                "channel_name": workspace["channel"]["name"],
            },
            headers=headers(other),
        ).status_code
        == 404
    )


@pytest.mark.smoke
def test_board_and_bot_edits_reset_committed_card_positions(client, db, sign_in):
    """Issues.save and Boards.delete persist rank clearing together with each edit."""
    from app.boundary.issue_tools import call_issue_tool
    from app.models import Issue, IssueBoard, Workspace

    workspace = Workspace(name="Issue position changes", require_login=True)
    db.add(workspace)
    db.flush()
    network = workspace.id
    auth = sign_in({"id": network}, "mia")
    db.add_all([
        IssueBoard(id=key, workspace_id=network, name=name, created_by="human:mia@issue.test")
        for key, name in (("sales", "Sales"), ("shipping", "Shipping"))
    ])
    db.flush()
    db.add(Issue(id="card", workspace_id=network, number=1, title="Estimate", created_by="human:mia@issue.test",
                 status="open", kanban_position=50))
    db.commit()

    def setup_rank(board, status):
        with Session(db.get_bind()) as writer:
            issue = writer.get(Issue, "card")
            issue.board_id, issue.status, issue.kanban_position = board, status, 50
            writer.commit()

    def read_position():
        with Session(db.get_bind()) as reader:
            card = reader.get(Issue, "card")
            return card.board_id, card.status, card.kanban_position

    assert read_position() == (None, "open", 50)
    patch = client.patch("/v1/issues/card", params={"network": network}, headers=auth, json={"board_id": "sales"})
    assert patch.status_code == 200, patch.text
    assert read_position() == ("sales", "open", None)
    setup_rank("sales", "open")
    dropped = client.delete("/v1/issues/boards/sales", params={"network": network}, headers=auth)
    assert dropped.status_code == 200 and dropped.json()["data"]["moved_issues"] == 1
    assert read_position() == (None, "open", None)
    for board, status, change, expected in (
        (None, "open", {"board": "Shipping"}, ("shipping", "open", None)),
        ("shipping", "open", {"status": "closed"}, ("shipping", "closed", None)),
        ("shipping", "closed", {"board": "Team issues"}, (None, "closed", None)),
    ):
        setup_rank(board, status)
        with Session(db.get_bind()) as writer:
            result = call_issue_tool(writer, network, "agent-alpha", "workspace_update_issue", {"number": 1, **change})
            assert not result["isError"], result
        assert read_position() == expected


def test_promote_and_link_existing_thread_is_idempotent(client, workspace):
    with patch("app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.stage_room") as emit, patch("app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.stage_post", emit):
        issue = create(client, workspace, channel_name=workspace["channel"]["name"])
        for _ in range(2):
            assert (
                client.post(
                    path(workspace, f"/{issue['id']}/links"),
                    headers=headers(workspace),
                    json={"channel_name": workspace["channel"]["name"]},
                ).status_code
                == 200
            )
        emit.assert_not_called()
    assert len(detail(client, workspace, issue)["threads"]) == 1


def test_start_agent_work_with_discussion_context(client, workspace, db):
    issue = create(client, workspace)
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta"))
    db.commit()
    client.post(
        path(workspace, f"/{issue['id']}/comments"),
        headers=headers(workspace),
        json={"content": "Keep the first screen simple."},
    )
    response = request_work(client, workspace, issue, ("agent-alpha", "agent-beta"), "Investigate and propose options")
    assert response.status_code == 200, response.text
    name = response.json()["data"]["channel_name"]
    result = detail(client, workspace, issue)
    assert result["status"] == "in_progress"
    assert set(result["threads"][0]["agents"]) == {"agent-alpha", "agent-beta"}
    event = (
        db.execute(
            select(EventRecord).where(
                EventRecord.target == f"channel/{name}",
                EventRecord.type == "workspace.message.posted",
            )
        )
        .scalars()
        .first()
    )
    assert event is not None and event.source == "human:alice"
    for expected in (
        "Keep the first screen simple.",
        "Investigate and propose options",
        "People cannot find their first step",
    ):
        assert expected in event.payload["content"]


@pytest.mark.smoke
def test_smoke_removed_issue_work_routes_leave_workspace_tasks_available(client, workspace):
    """Workspace Tasks still accepts a card after the issue task and thread routes were removed."""
    issue = create(client, workspace)
    assert client.post(path(workspace, f"/{issue['id']}/tasks"), headers=headers(workspace),
                       json={"title": "Old issue task"}).status_code == 404
    assert client.post(path(workspace, f"/{issue['id']}/threads"), headers=headers(workspace),
                       json={"agents": ["agent-alpha"], "instruction": "Legacy"}).status_code == 404
    assert client.post("/v1/tasks", headers=headers(workspace),
                       json={"network": workspace["id"], "title": "Standalone task"}).status_code == 200


def test_an_empty_source_event_id_fails_the_comment_write(client, workspace):
    issue = create(client, workspace)
    without_server_exceptions = TestClient(client.app, raise_server_exceptions=False)
    response = without_server_exceptions.post(path(workspace, f"/{issue['id']}/comments"), headers=headers(workspace),
                                              json={"content": "A plain comment", "source_event_id": ""})
    assert response.status_code == 500
    assert detail(client, workspace, issue)["comments"] == []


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


def test_issue_kickoff_keeps_builtin_assistant_notice(client, workspace, db, cloud_dispatch):
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="yumi", agent_type="cloud:openagents"))
    db.commit()
    issue = create(client, workspace, description="The earlier note from @yumi is context.")
    response = request_work(client, workspace, issue)
    assert response.status_code == 200, response.text
    room = response.json()["data"]["channel_name"]
    assert cloud_dispatch.call_args.args[1]["metadata"]["target_agents"] == ["agent-alpha"]
    notice = db.scalars(select(EventRecord).where(
        EventRecord.target == f"channel/{room}",
        EventRecord.source == "system:workspace",
        EventRecord.metadata_["system_notice"].as_string() == "builtin_not_in_thread",
    )).one()
    assert "yumi" in notice.payload["content"]
    assert notice.metadata_["target_agents"] == ["__no_response__"]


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


@pytest.mark.smoke
@pytest.mark.parametrize("copy_first", [False, True], ids=["projected", "copied"])
def test_agent_request_carries_comment_attachments(client, workspace, db, cloud_dispatch, copy_first):
    from app.models import FileRecord, IssueComment, KnowledgeEntry
    db.add(FileRecord(id='clip', workspace_id=workspace['id'], filename='bug.mp4', content_type='video/mp4',
                      size=9, storage_key='k', uploaded_by='human:alice', owner='alice', visibility='public'))
    knowledge = KnowledgeEntry(workspace_id=workspace["id"], slug="runtime-guide", title="Runtime guide",
                               created_by="human:alice", visibility="public")
    ordinary = Channel(workspace_id=workspace["id"], name="ordinary-chat", visibility="public", is_channel=True)
    prior_work = Channel(workspace_id=workspace["id"], name="prior-work", visibility="public")
    db.add_all([knowledge, ordinary, prior_work])
    db.commit()
    issue = create(client, workspace)
    for room in (ordinary, prior_work):
        assert client.post(path(workspace, f"/{issue['id']}/links"), headers=headers(workspace),
                           json={"channel_name": room.name}).status_code == 200
    for key, room, kind, content in (
        ("off-topic", ordinary, "chat", "Ordinary room chatter"),
        ("previous-result", prior_work, "chat", "The cache replaces the roster."),
        ("private-thought", prior_work, "thinking", "Internal thinking"),
    ):
        db.add(EventRecord(id=key, network_id=workspace["id"], target=f"channel/{room.name}",
                           source="openagents:agent-alpha", type="workspace.message.posted", timestamp=100,
                           payload={"content": content, "message_type": kind}))
    previous_request = "@agent-alpha Investigate the cause"
    db.add(IssueComment(issue_id=issue["id"], author="human:alice", author_name="Alice",
                        content=previous_request, kind="comment"))
    db.commit()
    if copy_first:
        copied = client.post(path(workspace, f"/{issue['id']}/comments"), headers=headers(workspace),
                             json={"source_event_id": "previous-result"})
        assert copied.status_code == 200 and copied.json()["data"]["kind"] == "result", copied.text
    add_agents(client, workspace, issue)
    response = client.post(path(workspace, f"/{issue['id']}/comments"), headers=headers(workspace),
        json={'content': '@agent-alpha see the clip', 'source': 'human:alice', 'file_ids': ['clip'],
              'knowledge_ids': [knowledge.id, knowledge.id]})
    assert response.status_code == 200, response.text
    assert response.json()['data']['channel_name']
    assert response.json()['data']['content'].count('@knowledge:runtime-guide') == 1
    attachments = [{'file_id': 'clip', 'filename': 'bug.mp4', 'content_type': 'video/mp4', 'size': 9}]
    post = cloud_dispatch.call_args.args[1]['payload']
    assert post['attachments'] == attachments
    assert '@knowledge:runtime-guide' in post['content']
    assert post['content'].count("The cache replaces the roster.") == 1
    assert post['content'].count(previous_request) == 1
    assert 'openagents:agent-alpha' in post['content']
    assert 'Internal thinking' not in post['content']
    assert 'Ordinary room chatter' not in post['content']
    readback = detail(client, workspace, issue)
    [comment] = [row for row in readback['comments'] if row['id'] == response.json()['data']['id']]
    assert (comment['file_ids'], comment['attachments']) == (['clip'], attachments)
    assert readback['knowledge_ids'] == []
    db.refresh(knowledge)
    assert knowledge.visibility == "public"


# ── Deleting an issue ────────────────────────────────────────────────────────

def _delete(client, ws, issue, auth):
    return client.delete(path(ws, f"/{issue['id']}"), headers=auth)


@pytest.mark.smoke
def test_creator_deletes_issue_with_its_work_thread_only(client, workspace, db, two_members):
    from app.models import ApprovalRequest, IssueComment, IssueThread, KanbanTask, NotificationRecord
    issue = create(client, workspace, source='human:ann@acme.test')
    work = request_work(client, workspace, issue).json()['data']['channel_name']
    linked = workspace['channel']['name']
    assert client.post(path(workspace, f"/{issue['id']}/links"), headers=headers(workspace),
                       json={'channel_name': linked}).status_code == 200
    db.add_all([
        KanbanTask(id='card', workspace_id=workspace['id'], issue_id=issue['id'], title='Card', created_by='human:ann@acme.test'),
        NotificationRecord(id='signal', workspace_id=workspace['id'], created_by='human:ann@acme.test', title='t', message='m',
                           channel_name=f"issue:{issue['id']}", recipient_email='ben@acme.test', kind='issue'),
        NotificationRecord(id='done', workspace_id=workspace['id'], created_by='openagents:agent-alpha', title='t', message='m',
                           channel_name=work, recipient_email='ann@acme.test', kind='issue_completed',
                           action_ref=f"evt:{issue['id']}"),
        ApprovalRequest(id='ask', workspace_id=workspace['id'], channel_name=work, kind='issue_agent_request',
                        action='Use agent-alpha', requested_by='human:ben@acme.test', status='pending'),
    ])
    db.commit()

    assert client.get(path(workspace, f"/{issue['id']}"), headers=_bearer('ann')).json()['data']['can_delete'] is True
    assert client.get(path(workspace, f"/{issue['id']}"), headers=_bearer('ben')).json()['data']['can_delete'] is False
    # The list carries the same answer, so cards can offer Delete.
    for auth, allowed in ((_bearer('ann'), True), (_bearer('ben'), False), (headers(workspace), False)):
        assert [i['can_delete'] for i in client.get(path(workspace), headers=auth).json()['data']['issues']] == [allowed]
    # Attribution and the workspace token are not proof of who opened the issue.
    assert _delete(client, workspace, issue, _bearer('ben')).status_code == 403
    assert _delete(client, workspace, issue, headers(workspace)).status_code == 403
    assert detail(client, workspace, issue)['id'] == issue['id']

    response = _delete(client, workspace, issue, _bearer('ann'))
    assert response.status_code == 200, response.text
    assert client.get(path(workspace, f"/{issue['id']}"), headers=headers(workspace)).status_code == 404
    assert _delete(client, workspace, issue, _bearer('ann')).status_code == 404
    db.expire_all()
    status = {c.name: c.status for c in db.scalars(select(Channel).where(Channel.name.in_([work, linked])))}
    assert status == {work: 'deleted', linked: 'active'}
    assert db.get(KanbanTask, 'card').issue_id is None
    assert not db.scalars(select(IssueComment).where(IssueComment.issue_id == issue['id'])).all()
    assert not db.scalars(select(IssueThread).where(IssueThread.issue_id == issue['id'])).all()
    assert db.get(NotificationRecord, 'signal').status == 'dismissed'
    assert db.get(NotificationRecord, 'done').status == 'dismissed'
    assert db.get(ApprovalRequest, 'ask').status == 'expired'


def test_admin_deletes_any_issue_and_shared_work_thread_survives(client, workspace, db, two_members):
    from app.models import User, WorkspaceMembership
    issue = create(client, workspace, source='human:ann@acme.test')
    other = create(client, workspace, title='Follow-up', source='human:ann@acme.test')
    work = request_work(client, workspace, issue).json()['data']['channel_name']
    assert client.post(path(workspace, f"/{other['id']}/links"), headers=headers(workspace),
                       json={'channel_name': work}).status_code == 200
    ben = db.scalar(select(User).where(User.email == 'ben@acme.test'))
    db.scalar(select(WorkspaceMembership).where(WorkspaceMembership.user_id == ben.id)).role = 'admin'
    db.commit()
    assert client.get(path(workspace, f"/{issue['id']}"), headers=_bearer('ben')).json()['data']['can_delete'] is True
    assert _delete(client, workspace, issue, _bearer('ben')).status_code == 200
    db.expire_all()
    assert db.scalar(select(Channel).where(Channel.name == work)).status == 'active'
    assert [t['channel_name'] for t in detail(client, workspace, other)['threads']] == [work]


@pytest.mark.parametrize('value', ['2027-01-01', None])
def test_assignee_and_spoofed_creator_cannot_edit_due_date(client, workspace, two_members, value):
    issue = create(client, workspace, source='human:ann@acme.test')
    url = path(workspace, f"/{issue['id']}")
    client.patch(url, headers=_bearer('ann'), json={'assignee': 'human:ben@acme.test', 'due_date': '2026-12-31'})
    for auth in (_bearer('ben'), headers(workspace)):
        response = client.patch(url, headers=auth, json={'due_date': value, 'source': 'human:ann@acme.test', 'title': 'Must not save'})
        assert response.status_code == 403, response.text
    result = detail(client, workspace, issue)
    assert result['due_date'] == '2026-12-31'
    assert result['title'] == issue['title']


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


@pytest.mark.parametrize('shared', [False, True])
def test_new_agent_work_includes_previous_agent_reply_once(client, workspace, db, shared):
    import time
    issue = create(client, workspace)
    first = request_work(client, workspace, issue, instruction='Investigate the cause').json()['data']['channel_name']
    db.add_all([
        EventRecord(id='prior-finding', network_id=workspace['id'], type='workspace.message.posted',
                    source='openagents:agent-alpha', target=f'channel/{first}',
                    payload={'content': 'The discovery cache replaces the agent roster.', 'message_type': 'chat'}, timestamp=int(time.time() * 1000)),
        EventRecord(id='prior-thinking', network_id=workspace['id'], type='workspace.message.posted',
                    source='openagents:agent-alpha', target=f'channel/{first}',
                    payload={'content': 'INTERNAL_THINKING', 'message_type': 'thinking'}, timestamp=int(time.time() * 1000)),
        EventRecord(id='unlinked-finding', network_id=workspace['id'], type='workspace.message.posted',
                    source='openagents:agent-alpha', target='channel/unlinked',
                    payload={'content': 'UNRELATED_DISCUSSION', 'message_type': 'chat'}, timestamp=int(time.time() * 1000)),
    ])
    db.commit()
    if shared:
        assert client.post(path(workspace, f"/{issue['id']}/comments"), headers=headers(workspace),
                           json={'source_event_id': 'prior-finding'}).status_code == 200
    db.add(WorkspaceMember(workspace_id=workspace['id'], agent_name='agent-beta'))
    db.commit()
    followup = request_work(client, workspace, issue, names=('agent-beta',), instruction='Fix it using those findings')
    assert followup.status_code == 200, followup.text
    channel = followup.json()['data']['channel_name']
    kickoff = db.scalars(select(EventRecord).where(EventRecord.target == f'channel/{channel}', EventRecord.type == 'workspace.message.posted', EventRecord.source == 'human:alice')).first()
    content = kickoff.payload['content']
    assert content.count('The discovery cache replaces the agent roster.') == 1
    assert 'openagents:agent-alpha' in content
    assert 'Investigate the cause' in content
    assert 'Fix it using those findings' in content
    assert 'INTERNAL_THINKING' not in content
    assert 'UNRELATED_DISCUSSION' not in content


def test_work_request_includes_selected_knowledge_without_changing_issue_context(client, workspace, db, cloud_dispatch):
    from app.models import KnowledgeEntry
    entry = KnowledgeEntry(workspace_id=workspace['id'], slug='runtime-guide', title='Runtime guide @agent-beta',
                           created_by='human:alice', visibility='public')
    db.add(entry)
    db.commit()
    issue = create(client, workspace)
    add_agents(client, workspace, issue)
    response = client.post(path(workspace, f"/{issue['id']}/comments"), headers=headers(workspace),
                           json={'source': 'human:alice', 'content': '@agent-alpha', 'knowledge_ids': [entry.id, entry.id]})
    assert response.status_code == 200, response.text
    comment = response.json()['data']
    assert comment['content'].count('@knowledge:runtime-guide') == 1
    event = cloud_dispatch.call_args.args[1]
    assert '@knowledge:runtime-guide' in event['payload']['content']
    assert event['metadata']['target_agents'] == ['agent-alpha']
    assert detail(client, workspace, issue)['knowledge_ids'] == []
    db.refresh(entry)
    assert entry.visibility == 'public'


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


def test_share_results_preserves_attribution_and_is_idempotent(client, workspace, db):
    issue = create(client, workspace, channel_name=workspace["channel"]["name"])
    seed_reply(db, workspace, "reply")
    seed_reply(db, workspace, "thinking", message_type="thinking", timestamp=2)
    assert (
        detail(client, workspace, issue)["threads"][0]["latest_reply"]["id"] == "reply"
    )
    for _ in range(2):
        response = client.post(
            path(workspace, f"/{issue['id']}/comments"),
            headers=headers(workspace),
            json={
                "source_event_id": "reply",
                "source": "human:bob",
                "content": "forged",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["author"] == "openagents:agent-alpha"
        assert response.json()["data"]["content"] == "Here are my findings."
    result = detail(client, workspace, issue)
    assert len(result["comments"]) == 1 and result["status"] == "open"


def test_channel_replies_stay_out_of_the_issue(client, workspace, db):
    issue = create(client, workspace, channel_name=workspace["channel"]["name"])
    seed_reply(db, workspace, "reply")
    assert [c["id"] for c in detail(client, workspace, issue)["comments"]] == ["reply"]
    channel = db.scalar(select(Channel).where(Channel.workspace_id == workspace["id"],
                                              Channel.name == workspace["channel"]["name"]))
    channel.is_channel = True
    db.commit()
    result = detail(client, workspace, issue)
    assert result["comments"] == [] and len(result["threads"]) == 1
    kickoff_channel = request_work(client, workspace, issue).json()["data"]["channel_name"]
    kickoff = db.scalars(select(EventRecord).where(EventRecord.target == f"channel/{kickoff_channel}",
                                                   EventRecord.source == "human:alice")).first()
    assert "Here are my findings." not in kickoff.payload["content"]


def test_cannot_share_unlinked_or_nonchat_result(client, workspace, db):
    issue = create(client, workspace)
    seed_reply(db, workspace, "unlinked")
    url = path(workspace, f"/{issue['id']}/comments")
    assert (
        client.post(
            url, headers=headers(workspace), json={"source_event_id": "unlinked"}
        ).status_code
        == 404
    )
    client.post(
        path(workspace, f"/{issue['id']}/links"),
        headers=headers(workspace),
        json={"channel_name": workspace["channel"]["name"]},
    )
    seed_reply(db, workspace, "human", source="human:bob")
    seed_reply(db, workspace, "status", message_type="status")
    for event_id in ("human", "status", "missing"):
        assert (
            client.post(
                url, headers=headers(workspace), json={"source_event_id": event_id}
            ).status_code
            == 404
        )


def test_only_added_mentioned_agents_receive_request_even_when_context_mentions_others(client, workspace, db, cloud_dispatch):
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta"))
    db.commit()
    issue = create(client, workspace, description="@agent-beta is mentioned in background context")
    add_agents(client, workspace, issue)
    response = client.post(path(workspace, f"/{issue['id']}/comments"), headers=headers(workspace),
                           json={"content": "Please investigate @agent-alpha. Ask @agent-beta later."})
    assert response.status_code == 200 and response.json()["data"].get("channel_name"), response.text
    event = cloud_dispatch.call_args.args[1]
    assert event["metadata"]["target_agents"] == ["agent-alpha"]
    assert detail(client, workspace, issue)["threads"][0]["agents"] == ["agent-alpha"]


def test_assignment_handoffs_labels_and_paused(client, workspace, db, two_members):
    issue = create(client, workspace, source='human:ann@acme.test')
    url = path(workspace, f"/{issue['id']}")
    response = client.patch(url, headers=_bearer('ann'), json={'assignee':'human:ben@acme.test','labels':['Bug','Bug',' API '],'status':'paused'})
    assert response.status_code == 200, response.text
    assert response.json()['data']['labels'] == ['Bug','API']
    assert response.json()['data']['status'] == 'paused'
    agent = db.get(WorkspaceMember, (workspace['id'], 'agent-alpha'))
    agent.owner_email = 'ben@acme.test'
    db.commit()
    # Neither the creator nor the agent owner can assign an issue to an agent.
    for person in ('ann', 'ben'):
        assert client.patch(url, headers=_bearer(person), json={'assignee':'openagents:agent-alpha'}).status_code == 422
    # Preserve the ability to correct a legacy agent assignment.
    from app.models import Issue
    legacy = db.get(Issue, issue['id'])
    legacy.assignee = 'openagents:agent-alpha'
    db.commit()
    # The assigned agent's owner retains the ability to hand work to a human.
    assert client.patch(url, headers=_bearer('ben'), json={'assignee':'human:ann@acme.test'}).status_code == 200
    assert client.patch(url, headers=_bearer('ben'), json={'assignee':None}).status_code == 403
    assert client.patch(url, headers=_bearer('ann'), json={'labels':[' ']}).status_code == 422


def test_create_human_assignment_does_not_prepare_agent_run(client, workspace, db, two_members):
    from app.models import KanbanTask
    response = client.post(path(workspace), headers=_bearer('ann'), json={
        'title': 'Human follow-up', 'source': 'human:ann@acme.test', 'assignee': 'human:ben@acme.test',
    })
    assert response.status_code == 200, response.text
    issue = response.json()['data']
    assert issue['assignee_name'] == 'Ben'
    assert db.scalar(select(KanbanTask).where(KanbanTask.issue_id == issue['id'])) is None


@pytest.mark.parametrize('field', ['knowledge_ids', 'file_ids'])
def test_issue_context_rejects_unreadable_or_missing_resources(client, workspace, db, two_members, field):
    from app.models import Issue
    entry, file = seed_issue_context(db, workspace)
    selected = entry.id if field == 'knowledge_ids' else file.id
    for ids in ([selected], ['missing']):
        response = client.post(path(workspace), headers=_bearer('ben'), json={
            'title': 'Cannot attach', 'source': 'human:ben@acme.test', field: ids,
        })
        assert response.status_code == 404, response.text
    assert db.scalar(select(func.count()).select_from(Issue)) == 0
    db.refresh(file)
    assert file.visibility == 'private'


def test_issue_mention_work_inherits_context(client, workspace, db):
    entry, file = seed_issue_context(db, workspace, owner='human:test@example.com')
    issue = create(client, workspace, knowledge_ids=[entry.id], file_ids=[file.id])
    response = request_work(client, workspace, issue)
    assert response.status_code == 200, response.text
    events = db.scalars(select(EventRecord).where(EventRecord.type == 'workspace.message.posted')).all()
    kickoff = next(e for e in events if 'Requested work:' in (e.payload or {}).get('content', ''))
    assert '@knowledge:issue-context' in kickoff.payload['content']
    assert kickoff.payload['attachments'][0]['file_id'] == file.id


@pytest.mark.parametrize('role', ['admin', 'owner'])
def test_workspace_admin_edits_due_date_and_assignment_on_bot_issue(client, workspace, two_members, db, role):
    from app.models import User, WorkspaceMembership

    membership = db.scalar(select(WorkspaceMembership).join(User).where(
        WorkspaceMembership.workspace_id == workspace['id'],
        User.email == 'ann@acme.test',
    ))
    membership.role = role
    db.commit()
    issue = create(client, workspace, source='openagents:agent-alpha')
    assert issue['created_by'] == 'openagents:agent-alpha'
    assert issue['assignee'] is None
    url = path(workspace, f"/{issue['id']}")
    due_date = {'due_date': '2028-02-29'}
    assignment = {'assignee': 'human:ben@acme.test'}
    for values in (due_date, assignment):
        response = client.patch(url, headers=_bearer('ben'), json={**values, 'source': 'human:ann@acme.test'})
        assert response.status_code == 403, response.text
    response = client.patch(url, headers=headers(workspace), json={**due_date, 'source': issue['created_by']})
    assert response.status_code == 403, response.text

    for values in (due_date, assignment, {'due_date': None}, {'assignee': None}):
        response = client.patch(url, headers={**headers(workspace), **_bearer('ann')}, json={
            **values, 'source': issue['created_by'], 'source_name': 'Agent Alpha',
        })
        assert response.status_code == 200, response.text
        for key, value in values.items():
            assert detail(client, workspace, issue)[key] == value

    history = detail(client, workspace, issue)['comments']
    assert [(c['kind'], c['content']) for c in history] == [
        ('due_date', '2028-02-29'),
        ('activity', 'assigned this issue to Ben'),
        ('due_date', ''),
        ('activity', 'removed the assignment'),
    ]
    assert {(c['author'], c['author_name']) for c in history} == {('human:ann@acme.test', 'Ann')}


@pytest.mark.parametrize("instruction", ["", "Investigate the screenshots"])
def test_invite_then_mention_posts_discussion_and_dispatches_without_changing_assignee(client, workspace, db, instruction):
    from app.models import KanbanTask
    issue = create(client, workspace)
    add_agents(client, workspace, issue)
    add_agents(client, workspace, issue)  # safe retry after a comment failure
    content = "@agent-alpha" + (" " + instruction if instruction else "")
    response = client.post(path(workspace, f"/{issue['id']}/comments"), headers=headers(workspace),
                           json={"content": content, "source": "human:alice"})
    assert response.status_code == 200, response.text
    assert response.json()["data"].get("channel_name")
    result = detail(client, workspace, issue)
    assert result["assignee"] is None
    assert result["status"] == "in_progress"
    assert len([p for p in result["participants"] if p["source"] == "openagents:agent-alpha"]) == 1
    assert any(c["content"] == content for c in result["comments"])
    assert result["threads"][0]["agents"] == ["agent-alpha"]
    assert db.scalar(select(KanbanTask).where(KanbanTask.issue_id == issue['id'])) is None


def test_followup_does_not_copy_private_linked_replies_into_public_work(client, workspace, db):
    import time
    channel = db.scalar(select(Channel).where(Channel.workspace_id == workspace['id'], Channel.name == workspace['channel']['name']))
    channel.visibility = 'private'
    db.commit()
    issue = create(client, workspace, channel_name=channel.name)
    seed_reply(db, workspace, 'private-result', timestamp=int(time.time() * 1000))
    # A new agent starts a public thread, so private results must not be copied.
    assert any(c['content'] == 'Here are my findings.' for c in detail(client, workspace, issue)['comments'])
    db.add(WorkspaceMember(workspace_id=workspace['id'], agent_name='agent-beta'))
    db.commit()
    result = request_work(client, workspace, issue, names=('agent-beta',)).json()['data']
    kickoff = db.scalars(select(EventRecord).where(EventRecord.target == 'channel/' + result['channel_name'], EventRecord.type == 'workspace.message.posted')).first()
    assert 'Here are my findings.' not in kickoff.payload['content']


@pytest.mark.parametrize('selection', ['private', 'missing', 'deleted', 'foreign'])
def test_request_context_checks_access_before_saving_or_dispatching(client, workspace, db, two_members, selection):
    from app.models import IssueComment
    entry, _ = seed_issue_context(db, workspace)
    issue = create(client, workspace)
    add_agents(client, workspace, issue)
    selected = entry.id
    if selection == 'missing': selected = 'missing-knowledge'
    if selection == 'deleted': entry.status = 'deleted'
    if selection == 'foreign':
        other = client.post('/v1/workspaces', json={'name': 'Other workspace'}).json()['data']
        entry.workspace_id = other['workspaceId']
    db.commit()
    with patch('app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.stage_room') as emit, patch('app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.stage_post', emit):
        response = client.post(path(workspace, f"/{issue['id']}/comments"), headers=_bearer('ben'),
            json={'content': '@agent-alpha investigate', 'knowledge_ids': [selected]})
        assert response.status_code == 404, response.text
        emit.assert_not_called()
    assert db.scalar(select(func.count()).select_from(IssueComment).where(IssueComment.issue_id == issue['id'])) == 0


def test_direct_mentions_continue_latest_thread_and_reply_targets_exact_thread(client, workspace, db, cloud_dispatch):
    from app.models import ChannelMember, IssueThread
    issue = create(client, workspace)
    first = request_work(client, workspace, issue).json()['data']['channel_name']
    other = Channel(workspace_id=workspace['id'], name='newer-work', last_event_at=10**13)
    db.add(other)
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta"))
    db.flush()
    db.add_all([ChannelMember(channel_id=other.id, agent_name='agent-alpha'),
                IssueThread(issue_id=issue['id'], channel_id=other.id),
                EventRecord(id='original-answer', network_id=workspace['id'], type='workspace.message.posted',
                    source='openagents:agent-alpha', target=f'channel/{first}',
                    payload={'content': 'Original answer', 'message_type': 'chat'}, timestamp=10)])
    db.commit()
    before = db.scalar(select(func.count()).select_from(Channel))
    quote = "\n> @agent-beta old request"
    result = request_work(client, workspace, issue, instruction='Follow up' + quote).json()['data']
    assert result['channel_name'] == 'newer-work'
    assert cloud_dispatch.call_args.args[1]['payload']['content'] == '@agent-alpha Follow up' + quote
    assert cloud_dispatch.call_args.args[1]['metadata']['target_agents'] == ['agent-alpha']
    answer = next(c for c in detail(client, workspace, issue)['comments'] if c['id'] == 'original-answer')
    assert answer['reply_channel_name'] == first
    response = client.post(path(workspace, f"/{issue['id']}/comments"), headers=headers(workspace),
        json={'content': '@agent-alpha Fix this one' + quote, 'source': 'human:alice', 'reply_to_event_id': 'original-answer'})
    assert response.status_code == 200, response.text
    assert response.json()['data']['channel_name'] == first
    assert cloud_dispatch.call_args.args[1]['target'] == f'channel/{first}'
    assert cloud_dispatch.call_args.args[1]['payload']['content'] == '@agent-alpha Fix this one' + quote
    assert cloud_dispatch.call_args.args[1]['metadata']['target_agents'] == ['agent-alpha']
    assert all(member.agent_name == 'agent-alpha' for member in db.scalars(
        select(ChannelMember).join(Channel).where(Channel.name.in_([first, 'newer-work']))
    ))
    assert db.scalar(select(func.count()).select_from(Channel)) == before


def test_comment_attachments_are_saved_and_shown(client, workspace, db, two_members):
    from app.models import FileRecord
    db.add(FileRecord(id='shot', workspace_id=workspace['id'], filename='shot.png', content_type='image/png',
                      size=3, storage_key='k', uploaded_by='human:ann@acme.test', owner='ann@acme.test',
                      visibility='public'))
    db.commit()
    issue = create(client, workspace)
    response = client.post(path(workspace, f"/{issue['id']}/comments"), headers=_bearer('ann'),
        json={'content': '', 'file_ids': ['shot']})
    assert response.status_code == 200, response.text
    [comment] = [c for c in detail(client, workspace, issue)['comments'] if c['kind'] == 'comment']
    assert comment['file_ids'] == ['shot']
    assert comment['attachments'] == [{'file_id': 'shot', 'filename': 'shot.png', 'content_type': 'image/png', 'size': 3}]
    missing = client.post(path(workspace, f"/{issue['id']}/comments"), headers=_bearer('ann'),
        json={'content': 'see', 'file_ids': ['nope']})
    assert missing.status_code == 404


def test_comment_attachments_reject_foreign_and_unreadable_files(client, workspace, db, two_members):
    from app.models import FileRecord
    data = client.post("/v1/workspaces", json={"name": "Other", "agent_name": "other-agent"}).json()["data"]
    db.add_all([
        FileRecord(id='foreign', workspace_id=data['workspaceId'], filename='x.png', content_type='image/png',
                   size=3, storage_key='k', uploaded_by='human:ann@acme.test', owner='ann@acme.test',
                   visibility='public'),
        FileRecord(id='bens', workspace_id=workspace['id'], filename='y.png', content_type='image/png',
                   size=3, storage_key='k', uploaded_by='human:ben@acme.test', owner='ben@acme.test',
                   visibility='private'),
    ])
    db.commit()
    issue = create(client, workspace)
    for file_id in ('foreign', 'bens'):
        response = client.post(path(workspace, f"/{issue['id']}/comments"), headers=_bearer('ann'),
            json={'content': 'see', 'file_ids': [file_id]})
        assert response.status_code == 404, file_id
    assert db.get(FileRecord, 'bens').visibility == 'private'
    too_many = client.post(path(workspace, f"/{issue['id']}/comments"), headers=_bearer('ann'),
        json={'content': 'see', 'file_ids': [f'f{i}' for i in range(21)]})
    assert too_many.status_code == 422
    assert not [c for c in detail(client, workspace, issue)['comments'] if c['kind'] == 'comment']


def test_failed_kickoff_keeps_thread_link_for_recovery(client, workspace):
    issue = create(client, workspace)

    with patch("app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.event_write_allowed",
               side_effect=[True, False]):
        response = request_work(client, workspace, issue)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["dispatch_error"] == DISPATCH_FAILED
    assert "channel_name" not in data
    result = detail(client, workspace, issue)
    assert len(result["threads"]) == 1
    assert result["threads"][0]["channel_name"].startswith("issue-work-")
    assert [row["id"] for row in result["comments"]] == [data["id"]]
    assert result["status"] == "open"


def test_add_issue_participants_persists_people_and_agents_without_starting_work(client, workspace, db, two_members):
    issue = create(client, workspace)
    url = path(workspace, f"/{issue['id']}/participants")
    selection = [{"kind": "human", "id": "ANN@acme.test"}, {"kind": "agent", "id": "agent-alpha"}]
    before = db.scalar(select(func.count()).select_from(Channel))
    with patch("app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.stage_room") as emit, patch("app.infrastructure.postgres.issue_discussion.PostgresIssueWorkRooms.stage_post", emit):
        for _ in range(2):
            response = client.post(url, headers=_bearer("ben"), json={"participants": selection})
            assert response.status_code == 200, response.text
        emit.assert_not_called()
    saved = detail(client, workspace, issue)["participants"]
    assert {p["source"] for p in saved} == {"human:alice", "human:ann@acme.test", "openagents:agent-alpha"}
    assert next(p["name"] for p in saved if p["source"] == "human:ann@acme.test") == "Ann"
    assert len(saved) == 3
    assert db.scalar(select(func.count()).select_from(Channel)) == before
    assert detail(client, workspace, issue)["status"] == "open"


@pytest.mark.parametrize("person", [
    {"kind": "human", "id": "outsider@example.com"},
    {"kind": "agent", "id": "unregistered"},
    {"kind": "group", "id": "all"},
])
def test_invalid_issue_participants_are_atomic(client, workspace, two_members, person):
    issue = create(client, workspace)
    response = client.post(path(workspace, f"/{issue['id']}/participants"), headers=_bearer("ann"),
                           json={"participants": [{"kind": "human", "id": "ben@acme.test"}, person]})
    assert response.status_code == 422
    assert [p["source"] for p in detail(client, workspace, issue)["participants"]] == ["human:alice"]


def test_creator_sets_changes_and_clears_calendar_due_date(client, workspace, two_members):
    issue = create(client, workspace, source='human:ann@acme.test')
    assert issue['due_date'] is None
    url = path(workspace, f"/{issue['id']}")
    for value in ('2028-02-29', '2028-03-01', None):
        response = client.patch(url, headers=_bearer('ann'), json={'due_date': value, 'source': 'human:ben@acme.test'})
        assert response.status_code == 200, response.text
        assert response.json()['data']['due_date'] == value
        assert detail(client, workspace, issue)['due_date'] == value
    history = detail(client, workspace, issue)['comments']
    assert [(c['kind'], c['content'], c['author']) for c in history] == [
        ('due_date', '2028-02-29', 'human:ann@acme.test'),
        ('due_date', '2028-03-01', 'human:ann@acme.test'),
        ('due_date', '', 'human:ann@acme.test'),
    ]
    # Omission and a no-op clear preserve the value/history.
    client.patch(url, headers=_bearer('ann'), json={'title': 'Updated'})
    client.patch(url, headers=_bearer('ann'), json={'due_date': None})
    assert len(detail(client, workspace, issue)['comments']) == 3


@pytest.mark.parametrize(("invalid", "status", "explanation"), [
    ("missing", 404, "Agent reply not found in this issue's linked work"),
    ("unlinked", 404, "Agent reply not found in this issue's linked work"),
    ("thinking", 404, "Agent reply not found in this issue's linked work"),
    ("archived", 409, "This thread cannot receive replies"),
    ("other-agent", 422, "Mention an agent in the thread you are replying to"),
    ("bot-author", 422, "Only human comments can reply to agent work"),
])
def test_invalid_reply_does_not_save_comment_or_dispatch(
    client, workspace, db, cloud_dispatch, invalid, status, explanation
):
    issue = create(client, workspace, channel_name=workspace['channel']['name'])
    seed_reply(db, workspace, 'answer', message_type='thinking' if invalid == 'thinking' else 'chat')
    if invalid == 'unlinked':
        from app.models import IssueThread
        db.query(IssueThread).filter(IssueThread.issue_id == issue['id']).delete()
    if invalid == 'archived':
        db.scalar(select(Channel).where(Channel.workspace_id == workspace['id'], Channel.name == workspace['channel']['name'])).status = 'archived'
    if invalid == 'other-agent':
        db.add(WorkspaceMember(workspace_id=workspace['id'], agent_name='agent-beta'))
        db.commit()
        add_agents(client, workspace, issue, ('agent-beta',))
    db.commit()
    before = len(detail(client, workspace, issue)['comments'])
    cloud_dispatch.reset_mock()
    response = client.post(path(workspace, f"/{issue['id']}/comments"), headers=headers(workspace),
        json={'content': '@agent-beta hi' if invalid == 'other-agent' else '@agent-alpha hi',
              'reply_to_event_id': 'missing' if invalid == 'missing' else 'answer',
              **({'source': 'openagents:agent-alpha'} if invalid == 'bot-author' else {})})
    assert (response.status_code, response.json()["detail"]) == (status, explanation)
    assert len(detail(client, workspace, issue)['comments']) == before
    cloud_dispatch.assert_not_called()
