"""Service audiences never grant general access to their backing agent."""
import pytest
from sqlalchemy import delete, select

from app.business.room_routing import HumanMentionRule
from app.models import ApprovalRequest, EventRecord, ResourceGrant, WorkspaceMember
from app.routers import agent_services
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.test_visibility import no_push  # noqa: F401

@pytest.fixture
def service_users(workspace, db, sign_in):
    mia = sign_in(workspace, "mia")
    adam = sign_in(workspace, "adam", role="admin")
    agent = db.get(WorkspaceMember, (workspace['id'], 'agent-alpha'))
    agent.owner_email = 'mia@issue.test'
    db.execute(delete(ResourceGrant).where(ResourceGrant.resource_kind == 'agent'))
    db.commit()
    return mia, adam


def path(ws, suffix=''):
    return f"/v1/services{suffix}?network={ws['id']}"


def make(client, ws, owner, name='Review', **kwargs):
    response = client.post(path(ws), headers=owner,
                           json=dict(agent_name='agent-alpha', name=name, instructions=f'Only {name}', **kwargs))
    assert response.status_code == 200, response.text
    return response.json()['data']


def share(client, ws, sid, owner):
    response = client.post('/v1/grants', headers=owner, json={
        'network': ws['id'], 'resource_kind': 'service', 'resource_id': sid,
        'grantee_kind': 'human', 'grantee_id': 'adam@issue.test', 'rights': ['act'],
    })
    assert response.status_code == 200, response.text
    return response.json()['data']['id']


def test_separate_audiences_and_private_agent(client, workspace, db, service_users, monkeypatch):
    mia, adam = service_users
    db.add(WorkspaceMember(workspace_id=workspace["id"], agent_name="agent-beta", status="online"))
    db.commit()
    review = make(client, workspace, mia)
    deploy = make(client, workspace, mia, 'Deploy')
    share(client, workspace, review['id'], mia)
    assert [s['id'] for s in client.get(path(workspace), headers=adam).json()['data']] == [review['id']]
    assert 'instructions' not in client.get(path(workspace), headers=adam).json()['data'][0]
    assert len(client.get(path(workspace), headers=mia).json()['data']) == 2
    discovery = client.get(f"/v1/discover?network={workspace['id']}", headers=adam).json()['data']
    assert not any(a['address']=='openagents:agent-alpha' for a in discovery['agents'])
    forged = client.post('/v1/events', headers=adam, json={
        'network': workspace['id'], 'type': 'network.channel.create', 'source': 'human:user', 'target': 'core',
        'payload': {'name': 'stolen', 'participants': ['agent-alpha']},
    })
    assert forged.status_code == 403
    denied = client.post(path(workspace, f"/{deploy['id']}/requests"), headers=adam, json={'content': 'Do it'})
    assert denied.status_code == 403
    rules = []
    stage = agent_services.try_stage_message_blocking

    def record_rule(*args, **kwargs):
        rules.append(kwargs.get("mention_rule"))
        return stage(*args, **kwargs)

    monkeypatch.setattr(agent_services, "try_stage_message_blocking", record_rule)
    text = "Check code with @agent-beta"
    result = client.post(path(workspace, f"/{review['id']}/requests"), headers=adam, json={'content': text})
    assert result.status_code == 200, result.text
    assert rules == [HumanMentionRule.LEADING_FIRST]
    channel = result.json()['data']['channel']
    event = db.scalars(select(EventRecord).where(
        EventRecord.target == f'channel/{channel}', EventRecord.type == 'workspace.message.posted',
    )).one()
    assert event.payload['content'] == f'@agent-alpha {text}'
    assert event.metadata_['target_agents'] == ['agent-alpha']
    context = client.get('/v1/agents/agent-alpha/shared-context', headers={'X-Workspace-Token': workspace['token']},
                         params={'network': workspace['id'], 'channel': channel, 'requester_email': 'adam@issue.test'})
    assert context.status_code == 200,context.text
    assert context.json()['data']['shared_instructions']=='Only Review'
    assert client.patch(path(workspace, f"/{review['id']}"), headers=adam,
                        json={'agent_name': 'agent-alpha', 'name': 'Hijack'}).status_code == 403


def test_revocation_and_service_specific_approval(client, workspace, db, service_users):
    mia, adam = service_users
    service = make(client, workspace, mia, request_approver_email='mia@issue.test')
    grant = share(client, workspace, service['id'], mia)
    result = client.post(path(workspace, f"/{service['id']}/requests"), headers=adam, json={'content': 'Check code'})
    assert result.status_code == 200, result.text
    approval = db.scalars(select(ApprovalRequest).where(ApprovalRequest.kind == 'service_request')).one()
    assert approval.assignee_email == 'mia@issue.test'
    event = db.get(EventRecord, approval.policy_requirements['trigger_event_id'])
    assert event.metadata_['target_agents'] == ['__no_response__']
    assert client.delete(f"/v1/grants/{grant}?network={workspace['id']}", headers=mia).status_code == 200
    assert client.post(path(workspace, f"/{service['id']}/requests"), headers=adam,
                       json={'content': 'Retry'}).status_code == 403
    response = client.post(f"/v1/approvals/{approval.id}/approve", headers=mia, json={'network': workspace['id']})
    assert response.status_code == 403, response.text
