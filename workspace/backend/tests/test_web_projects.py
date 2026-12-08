import base64
from app.models import FileRecord
from app.storage import LocalFileStore
from app.routers import web_projects
from tests.test_visibility import _bearer, people, no_push  # noqa: F401
from tests.test_thread_agent_settings import setup_thread
import pytest

pytestmark = pytest.mark.smoke


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    # The Workspace's file store: Files stores a project's bundle, the router reads it back.
    from app import storage
    monkeypatch.setattr(storage, '_store', LocalFileStore(str(tmp_path)))


def body(workspace, **updates):
    files = {'index.html':'<img src="assets/chart.svg"><link rel="stylesheet" href="assets/site.css"><script type="module" src="assets/app.js"></script>',
             'assets/chart.svg':'<svg xmlns="http://www.w3.org/2000/svg"/>', 'assets/site.css':'body{color:blue}',
             'assets/app.js':'fetch("./data.json").then(r=>r.json())', 'data.json':'{"count":12}'}
    return {'network':workspace['id'], 'title':'Dashboard', 'entrypoint':'index.html',
            'files':[{'path':p,'content_base64':base64.b64encode(c.encode()).decode()} for p,c in files.items()], **updates}


def create(client, workspace, **updates):
    return client.post('/v1/web-projects', headers=_bearer('mia',workspace), json=body(workspace,**updates))


def preview(client,workspace,pid,user='mia'):
    return client.post(f'/v1/web-projects/{pid}/preview?network={workspace["id"]}',headers=_bearer(user,workspace))


def test_bundle_preview_assets_and_stable_pin_update(client,workspace,people,db):
    setup_thread(client,workspace,db)
    result=create(client,workspace,channel_name='settings-test',visibility='inherit')
    assert result.status_code==200, result.text
    project=result.json()['data']; pid=project['id']
    ref={'kind':'file','id':pid}
    assert client.patch('/v1/channels/settings-test/artifact',headers=_bearer('mia',workspace),json={'network':workspace['id'],'artifact':ref}).status_code==200
    data=preview(client,workspace,pid,'vic').json()['data']
    assert data['can_update']  # Thread participants inherit collaboration rights.
    url=data['preview_path']; base=url.rsplit('/',1)[0]
    html=client.get(url)
    assert html.status_code==200
    assert 'src="assets/chart.svg"' in html.text
    assert 'sandbox allow-scripts;' in html.headers['content-security-policy']
    assert 'connect-src testserver/v1/project-preview/' in html.headers['content-security-policy']
    assert 'allow-same-origin' not in html.headers['content-security-policy']
    assert html.headers['cache-control']=='no-store'
    assert html.headers['access-control-allow-origin']=='*'
    for name in ['assets/chart.svg','assets/site.css','assets/app.js','data.json']:
        assert client.get(base+'/'+name).status_code==200
    assert client.get(base+'/__openagents_project__.json').status_code==404
    assert client.get(base+'/%2E%2E/secret').status_code==404
    update=body(workspace,title='Updated dashboard',expected_revision=project['revision'])
    result=client.put(f'/v1/web-projects/{pid}',headers=_bearer('mia',workspace),json=update)
    assert result.status_code==200, result.text
    assert result.json()['data']['id']==pid
    assert client.get(url).status_code==404
    assert client.put(f'/v1/web-projects/{pid}',headers=_bearer('mia',workspace),json=update).status_code==409
    pin=client.get(f'/v1/channels/settings-test/artifact?network={workspace["id"]}',headers=_bearer('mia',workspace)).json()['data']
    assert pin['artifact']==ref
    row=db.get(FileRecord,pid); db.refresh(row)
    assert row.visibility is None and row.channel_name=='settings-test'

    page = client.get("/v1/events", params={
        "network": workspace["id"], "type": "workspace.file.uploaded", "target": "channel/settings-test",
    }, headers={"X-Workspace-Token": workspace["token"]})
    assert page.status_code == 200, page.text
    events = page.json()["data"]["events"]
    assert len(events) == 2
    assert all(event["visibility"] == "channel" and event["payload"]["file_id"] == pid
               and event["payload"]["content_type"] == web_projects.PROJECT_TYPE for event in events)
