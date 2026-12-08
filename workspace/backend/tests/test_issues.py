"""Only mentions of agents on an issue dispatch work."""

from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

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


def test_workspace_isolation_and_credentials(client, workspace):
    issue = create(client, workspace)
    raw = client.post(
        "/v1/workspaces", json={"name": "Other", "agent_name": "other-agent"}
    ).json()["data"]
    other = {"id": raw["workspaceId"], "token": raw["token"]}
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
def test_private_linked_thread_is_hidden_from_non_participants(client, workspace, db, sign_in):
    """Access still reads real private rooms outside the issue list's bound port."""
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


def _signals(client, workspace, name):
    response = client.get('/v1/notifications', params={'network': workspace['id'], 'kinds': 'dm,mention,issue', 'is_read': 'false'},
                          headers=_bearer(name))
    assert response.status_code == 200, response.text
    return response.json()['data']


@pytest.mark.smoke
def test_smoke_issue_mention_stays_in_personal_signals_until_read(client, workspace, two_members):
    """Comment delivery, the personal inbox audience and clearing the unread row work together."""
    issue = create(client, workspace)
    response = client.post(path(workspace, f"/{issue['id']}/comments"), headers=_bearer('ann'),
        json={'content': '@ben@acme.test can you take a look? `@ann@acme.test`'})
    assert response.status_code == 200, response.text

    signals = _signals(client, workspace, 'ben')
    assert signals['unread_count'] == 1
    assert signals['notifications'][0]['channel_name'] == f"issue:{issue['id']}"
    assert signals['notifications'][0]['kind'] == 'mention'
    assert _signals(client, workspace, 'ann')['unread_count'] == 0
    # Personal signals stay out of the shared inbox.
    inbox = client.get('/v1/notifications', params={'network': workspace['id']}, headers=_bearer('ben'))
    assert inbox.json()['data']['unread_count'] == 0

    read = client.patch('/v1/notifications/read-channel',
        params={'network': workspace['id'], 'channel': f"issue:{issue['id']}"}, headers=_bearer('ben'))
    assert read.status_code == 200, read.text
    assert _signals(client, workspace, 'ben')['unread_count'] == 0


@pytest.mark.smoke
def test_agent_request_carries_comment_attachments(client, workspace, db, cloud_dispatch):
    from app.models import FileRecord
    db.add(FileRecord(id='clip', workspace_id=workspace['id'], filename='bug.mp4', content_type='video/mp4',
                      size=9, storage_key='k', uploaded_by='human:alice', owner='alice', visibility='public'))
    db.commit()
    issue = create(client, workspace)
    add_agents(client, workspace, issue)
    response = client.post(path(workspace, f"/{issue['id']}/comments"), headers=headers(workspace),
        json={'content': '@agent-alpha see the clip', 'source': 'human:alice', 'file_ids': ['clip']})
    assert response.status_code == 200, response.text
    assert response.json()['data']['channel_name']
    attachments = [{'file_id': 'clip', 'filename': 'bug.mp4', 'content_type': 'video/mp4', 'size': 9}]
    assert cloud_dispatch.call_args.args[1]['payload']['attachments'] == attachments
    [comment] = [row for row in detail(client, workspace, issue)['comments'] if row['kind'] == 'comment']
    assert (comment['file_ids'], comment['attachments']) == (['clip'], attachments)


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
