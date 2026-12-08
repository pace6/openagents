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
