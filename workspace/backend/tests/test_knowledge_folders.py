"""Shared folders do not disclose or grant access to private knowledge."""
from app.models import Workspace
from tests.test_visibility import _bearer, people, no_push  # noqa: F401


def test_folders_visible_but_private_entries_stay_private(client, workspace, people, db):
    network = workspace['id']
    def folder(path, user='mia'):
        return client.post('/v1/knowledge-folders', headers=_bearer(user, workspace), json={'network':network, 'path':path})
    assert folder('Engineering').status_code == 200
    assert folder('Engineering/Plans').status_code == 200
    assert folder('Engineering/Plans').status_code == 200
    for invalid in ['../secret', 'Engineering//Plans', 'Missing/Child', 'Engineering/../secret']:
        assert folder(invalid).status_code in (400,404)
    folders = client.get(f'/v1/knowledge-folders?network={network}', headers=_bearer('vic',workspace)).json()['data']['folders']
    assert folders == ['Engineering', 'Engineering/Plans']
    response = client.post('/v1/knowledge', headers=_bearer('mia',workspace), json={
        'network':network, 'title':'Launch notes', 'content':'Private plans', 'folder_path':'Engineering/Plans'})
    assert response.status_code == 200, response.text
    entry = response.json()['data']
    assert entry['path'] == '/Engineering/Plans/launch-notes'
    assert entry['visibility'] == 'private'
    rows = client.get(f'/v1/knowledge?network={network}', headers=_bearer('vic',workspace)).json()['data']['entries']
    assert entry['id'] not in [row['id'] for row in rows]
    assert client.get(f"/v1/knowledge/{entry['id']}", headers=_bearer('vic',workspace)).status_code == 403
    update = {'network':network, 'folder_path':'Engineering'}
    assert client.put(f"/v1/knowledge/{entry['id']}", headers=_bearer('vic',workspace), json=update).status_code == 403
    moved = client.put(f"/v1/knowledge/{entry['id']}", headers=_bearer('mia',workspace), json=update)
    assert moved.status_code == 200, moved.text
    assert moved.json()['data']['id'] == entry['id']
    assert moved.json()['data']['path'] == '/Engineering/launch-notes'
    assert moved.json()['data']['visibility'] == 'private'
    client.delete(f"/v1/knowledge/{entry['id']}?network={network}",headers=_bearer('mia',workspace))
    assert client.get(f"/v1/knowledge/{entry['id']}", headers=_bearer('mia',workspace)).status_code == 404


def test_wrong_workspace_cannot_move_or_delete_entry(client, workspace, people, db):
    other = Workspace(name='Other', slug='other-folder-test', password_hash='other-secret')
    db.add(other); db.commit()
    response = client.post('/v1/knowledge', headers=_bearer('mia',workspace), json={
        'network':workspace['id'], 'title':'Personal', 'content':'Secret'})
    entry = response.json()['data']['id']
    headers = {'X-Workspace-Token':'other-secret'}
    response = client.put(f'/v1/knowledge/{entry}', headers=headers, json={'network':str(other.id),'folder_path':''})
    assert response.status_code == 404, response.text
    assert client.delete(f'/v1/knowledge/{entry}?network={other.id}',headers=headers).status_code == 404


def _folder(client, ws, path, user='mia'):
    return client.post('/v1/knowledge-folders', headers=_bearer(user, ws), json={'network': ws['id'], 'path': path})


def _entry(client, ws, title, folder, user='mia', visibility=None):
    body = {'network': ws['id'], 'title': title, 'content': 'x', 'folder_path': folder}
    if visibility:
        body['visibility'] = visibility
    r = client.post('/v1/knowledge', headers=_bearer(user, ws), json=body)
    assert r.status_code == 200, r.text
    return r.json()['data']


def _rename(client, ws, path, new_path, user='mia'):
    return client.patch('/v1/knowledge-folders', headers=_bearer(user, ws),
                        json={'network': ws['id'], 'path': path, 'new_path': new_path})


def _folders(client, ws):
    return client.get(f"/v1/knowledge-folders?network={ws['id']}", headers=_bearer('mia', ws)).json()['data']['folders']


def test_rename_folder_moves_subfolders_and_entries(client, workspace, people, db):
    ws = workspace
    for p in ['Eng', 'Eng/Plans', 'Eng/Plans/Q1', 'Ops']:
        assert _folder(client, ws, p).status_code == 200
    a = _entry(client, ws, 'Top', 'Eng', visibility='public')
    b = _entry(client, ws, 'Deep', 'Eng/Plans/Q1', visibility='public')
    r = _rename(client, ws, 'eng', 'Engineering')  # found whatever its letter case
    assert r.status_code == 200, r.text
    assert r.json()['data'] == {'path': 'Engineering', 'updated': 2}
    assert _folders(client, ws) == ['Engineering', 'Engineering/Plans', 'Engineering/Plans/Q1', 'Ops']
    got = client.get(f"/v1/knowledge/{b['id']}", headers=_bearer('mia', ws)).json()['data']
    assert got['path'] == '/Engineering/Plans/Q1/deep'
    # Move under another folder
    assert _rename(client, ws, 'Engineering/Plans', 'Ops/Plans').status_code == 200
    assert _folders(client, ws) == ['Engineering', 'Ops', 'Ops/Plans', 'Ops/Plans/Q1']
    assert client.get(f"/v1/knowledge/{a['id']}", headers=_bearer('mia', ws)).json()['data']['folder_path'] == 'Engineering'
    # Changing only the letter case of its own name is fine
    assert _rename(client, ws, 'Ops', 'OPS').status_code == 200
    assert 'OPS/Plans/Q1' in _folders(client, ws)


def test_rename_folder_refusals(client, workspace, people, db):
    ws = workspace
    for p in ['Policies', 'Notes', 'Notes/Sub']:
        assert _folder(client, ws, p).status_code == 200
    assert _rename(client, ws, 'Notes', 'policies').status_code == 409
    assert _rename(client, ws, 'Notes', 'Notes/Sub/Inner').status_code == 400
    assert _rename(client, ws, 'Notes', 'Missing/Notes').status_code == 404
    assert _rename(client, ws, 'Nope', 'Other').status_code == 404
    assert _rename(client, ws, 'Notes', 'Other', user='vic').status_code == 403
    # Someone's private entry inside: a member who cannot act on it cannot rename
    _entry(client, ws, 'Secret', 'Notes/Sub', user='adam', visibility='private')
    r = _rename(client, ws, 'Notes', 'Other')
    assert r.status_code == 403 and '1' in r.json()['message']
    assert _folders(client, ws) == ['Notes', 'Notes/Sub', 'Policies']
    assert _rename(client, ws, 'Notes', 'Other', user='adam').status_code == 200


def test_delete_folder_only_when_empty(client, workspace, people, db):
    ws = workspace
    for p in ['Old', 'Old/Empty']:
        assert _folder(client, ws, p).status_code == 200
    e = _entry(client, ws, 'Hidden', 'Old/Empty', user='adam', visibility='private')
    url = f"/v1/knowledge-folders?network={ws['id']}&path=Old"
    r = client.delete(url, headers=_bearer('mia', ws))
    assert r.status_code == 409 and '1 entries' in r.json()['message']
    assert client.delete(url, headers=_bearer('vic', ws)).status_code == 403
    assert client.delete(f"/v1/knowledge/{e['id']}?network={ws['id']}", headers=_bearer('adam', ws)).status_code == 200
    r = client.delete(url, headers=_bearer('mia', ws))
    assert r.status_code == 200, r.text
    assert _folders(client, ws) == []
    assert client.delete(url, headers=_bearer('mia', ws)).status_code == 404
    # The trash still has the entry; restoring it makes its folders again
    trash = client.get(f"/v1/knowledge?network={ws['id']}&status=deleted", headers=_bearer('adam', ws)).json()['data']['entries']
    assert [t['id'] for t in trash] == [e['id']]
    r = client.post(f"/v1/knowledge/{e['id']}/restore", headers=_bearer('adam', ws), json={'network': ws['id']})
    assert r.status_code == 200, r.text
    assert r.json()['data']['path'] == '/Old/Empty/hidden'
    assert _folders(client, ws) == ['Old', 'Old/Empty']


def test_restore_from_trash(client, workspace, people, db):
    ws = workspace
    e = _entry(client, ws, 'Plan', '', user='mia', visibility='private')
    restore = lambda user: client.post(f"/v1/knowledge/{e['id']}/restore", headers=_bearer(user, ws), json={'network': ws['id']})
    assert restore('mia').status_code == 404  # not in the trash
    assert client.delete(f"/v1/knowledge/{e['id']}?network={ws['id']}", headers=_bearer('mia', ws)).status_code == 200
    assert restore('vic').status_code == 403
    # A new entry with the same title once failed with a 500 (the slug is unique in the trash too)
    other = _entry(client, ws, 'Plan', '', user='mia')
    assert other['slug'] == 'plan-2'
    r = restore('mia')
    assert r.status_code == 200, r.text
    assert r.json()['data']['slug'] == 'plan'
    assert client.get(f"/v1/knowledge/{e['id']}", headers=_bearer('mia', ws)).status_code == 200


def test_rename_moves_trashed_entries_with_the_folder(client, workspace, people, db):
    ws = workspace
    assert _folder(client, ws, 'A').status_code == 200
    e = _entry(client, ws, 'Gone', 'A')
    client.delete(f"/v1/knowledge/{e['id']}?network={ws['id']}", headers=_bearer('mia', ws))
    assert _rename(client, ws, 'A', 'B').status_code == 200
    r = client.post(f"/v1/knowledge/{e['id']}/restore", headers=_bearer('mia', ws), json={'network': ws['id']})
    assert r.json()['data']['folder_path'] == 'B'
    assert _folders(client, ws) == ['B']
