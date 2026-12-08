"""End-to-end happy path for editing the same Routine from phone and web."""
from tests.characterization_helpers import saved, sign_in  # noqa: F401


def test_phone_creation_and_web_edit_share_a_routine_and_its_queue(client, workspace, sign_in):
    headers = sign_in(workspace, "routine-member")
    origin = workspace['channel']['name']
    routine = saved(client.post('/v1/routines', params={'network': workspace['id']}, headers=headers, json={
        'network': workspace['id'], 'name': 'Weekday report', 'message': 'Read the overnight report',
        'source': 'openagents:agent-alpha', 'channel': origin, 'hour': 9, 'minute': 15, 'days': [0, 1, 2, 3, 4],
    }))
    edited = saved(client.patch(f"/v1/routines/{routine['id']}", headers=headers, json={
        'network': workspace['id'], 'name': 'Report', 'message': 'Read the overnight report',
        'source': 'agent-alpha', 'source_channel': origin, 'hour': 9, 'minute': 15, 'days': [0, 1, 2, 3, 4],
        'context': 'Report only new items',
    }))
    listed, = saved(client.get('/v1/routines', params={'network': workspace['id']}, headers=headers))['routines']
    assert listed == {**edited, 'latest_run': None}
    assert (listed['id'], listed['channel_name'], listed['source_channel_name'], listed['next_fires_at']) == (
        routine['id'], 'routines:agent-alpha', origin, routine['next_fires_at'],
    )
