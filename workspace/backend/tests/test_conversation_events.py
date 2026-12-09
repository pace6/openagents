"""Agent control events must never become human-facing conversations."""
from app.models import DirectThreadLink
from tests.test_people_messaging import people, quiet_side_effects, _as  # noqa: F401


def test_old_system_thread_links_no_longer_open_as_chats(client, db, workspace, people):
    session='dm:human:system,openagents:private-agent'
    link=DirectThreadLink(workspace_id=workspace['id'],session_key=session)
    db.add(link); db.commit()
    response=client.get(f"/v1/thread-links/{link.id}?network={workspace['id']}",headers=_as('adam',workspace))
    assert response.status_code==404
    response=client.post('/v1/thread-links',headers=_as('adam',workspace),json={'network':workspace['id'],'session_id':session})
    assert response.status_code==404
