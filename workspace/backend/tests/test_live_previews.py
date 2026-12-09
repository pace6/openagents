import pytest

from app.storage import LocalFileStore
from tests.test_visibility import _bearer, people, no_push  # noqa: F401

pytestmark = pytest.mark.smoke

URL = 'https://ray-retired-actual-advocate.trycloudflare.com/signup-preview/index.html'


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    # The Workspace's file store: Files stores a preview's content, the router reads it back.
    from app import storage
    monkeypatch.setattr(storage, '_store', LocalFileStore(str(tmp_path)))


def create(client, workspace, user='mia', **body):
    return client.post('/v1/live-previews', headers=_bearer(user, workspace),
                       json={'network': workspace['id'], 'url': URL, **body})


def create_as_agent(client, workspace, **body):
    return client.post('/v1/live-previews', headers={'X-Workspace-Token': workspace['token']},
                       json={'network': workspace['id'], 'url': URL, 'source': 'openagents:agent-alpha', 'visibility': 'private', **body})


def _fake_browser(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from app.routers import browser
    manager = MagicMock()
    manager.open_tab = AsyncMock(return_value={'session_id': 's', 'live_url': 'https://live.test/x', 'url': 'https://x.test/'})
    manager.close_tab = AsyncMock(return_value=(True, None))
    manager.is_cloud_for = MagicMock(return_value=False)
    monkeypatch.setattr(browser.BrowserManager, 'get', lambda: manager)
    return manager


def test_agents_cannot_open_a_tab_for_a_previewed_site(client, workspace, people, monkeypatch):
    manager = _fake_browser(monkeypatch)
    r = create_as_agent(client, workspace, title='Signup'); assert r.status_code == 200, r.text
    pid = r.json()['data']['id']
    headers = {'X-Workspace-Token': workspace['token']}
    other_page = 'https://ray-retired-actual-advocate.trycloudflare.com/share/flow.html'
    r = client.post('/v1/browser/tabs', headers=headers,
                    json={'network': workspace['id'], 'url': other_page, 'source': 'openagents:agent-alpha'})
    assert r.status_code == 409, r.text
    assert r.json()['data'] == {'error_code': 'live_preview_exists', 'live_preview_id': pid}
    assert f'/v1/files/{pid}' in r.json()['message']
    manager.open_tab.assert_not_called()
    # Other sites, and people, are unaffected.
    r = client.post('/v1/browser/tabs', headers=headers,
                    json={'network': workspace['id'], 'url': 'https://example.com/', 'source': 'openagents:agent-alpha'})
    assert r.status_code == 200, r.text
    r = client.post('/v1/browser/tabs', headers=headers,
                    json={'network': workspace['id'], 'url': other_page, 'source': 'human:user'})
    assert r.status_code == 200, r.text


def test_agents_cannot_navigate_a_tab_to_a_previewed_site(client, workspace, people, db, monkeypatch):
    from app.models import BrowserTab
    _fake_browser(monkeypatch)
    create_as_agent(client, workspace)
    tab = BrowserTab(workspace_id=workspace['id'], url='https://example.com/', created_by='openagents:agent-alpha')
    db.add(tab); db.commit()
    r = client.post(f'/v1/browser/tabs/{tab.id}/navigate', headers={'X-Workspace-Token': workspace['token']},
                    json={'url': URL, 'source': 'openagents:agent-alpha'})
    assert r.status_code == 409
    assert r.json()['data']['error_code'] == 'live_preview_exists'


def test_a_page_a_person_opens_leaves_agents_tabs_alone(client, workspace, people, db, monkeypatch):
    from app.models import BrowserTab
    manager = _fake_browser(monkeypatch)
    tab = BrowserTab(workspace_id=workspace['id'], url='https://ray-retired-actual-advocate.trycloudflare.com/', created_by='openagents:agent-alpha')
    db.add(tab); db.commit()
    data = create(client, workspace, visibility='private').json()['data']
    assert data['closed_browser_tabs'] == []
    r = client.post('/v1/browser/tabs', headers={'X-Workspace-Token': workspace['token']},
                    json={'network': workspace['id'], 'url': URL, 'source': 'openagents:agent-alpha'})
    assert r.status_code == 200, r.text
    manager.close_tab.assert_not_called()
