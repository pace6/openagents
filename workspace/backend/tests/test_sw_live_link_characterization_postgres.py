"""Live link authorization and uniqueness at the SW P1 baseline."""

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Channel, ChannelHumanMember, DirectThreadLink
from tests.characterization_helpers import saved, sign_in  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401
from tests.sw_characterization_helpers import requests_wait_in_order


def test_duplicate_direct_link_returns_the_committed_winner(client, workspace, sign_in, pg):
    """characterization; split in P2–P4."""
    first_person = sign_in(workspace, "direct-alex")
    second_person = sign_in(workspace, "direct-june")
    alex = "human:direct-alex@issue.test"
    june = "human:direct-june@issue.test"

    def create(headers, pair):
        with TestClient(client.app) as request:
            return request.post("/v1/thread-links", headers=headers, json={
                "network": workspace["id"], "session_id": f"dm:{pair}",
            })

    first, second = requests_wait_in_order(
        pg, ("INSERT INTO direct_thread_links",),
        lambda: create(first_person, f"{alex},{june}"),
        lambda: create(second_person, f"{june},{alex}"),
    )
    link = saved(first)
    assert saved(second) == link
    assert link["session_id"] == f"dm:{alex},{june}"
    with Session(pg) as observer:
        row, = observer.scalars(select(DirectThreadLink).where(DirectThreadLink.workspace_id == workspace["id"]))
        assert (row.id, row.session_key) == (link["id"], link["session_id"])


def test_live_room_link_rechecks_read_access_after_removal(client, db, pg, workspace, sign_in):
    """characterization; split in P2–P4."""
    owner = sign_in(workspace, "link-owner", "owner")
    reader = sign_in(workspace, "link-reader", "member")
    reader_email = "link-reader@issue.test"
    channel = Channel(workspace_id=workspace["id"], name="linked-private", title="Linked room",
                      visibility="private", owner_email="link-owner@issue.test")
    db.add(channel)
    db.flush()
    channel_id = channel.id
    channel_name = channel.name
    db.add_all([
        ChannelHumanMember(channel_id=channel_id, user_email="link-owner@issue.test"),
        ChannelHumanMember(channel_id=channel_id, user_email=reader_email),
    ])
    db.commit()
    query = {"network": workspace["id"]}
    link = saved(client.post("/v1/thread-links", headers=reader, json={**query, "session_id": channel_name}))
    location = f"/v1/thread-links/{link['id']}"
    assert saved(client.get(location, headers=reader, params=query)) == link

    removed = client.delete(f"/v1/channels/{channel_name}/participants/{reader_email}", headers=owner, params=query)
    assert removed.status_code == 200, removed.text
    with Session(pg) as observer:
        assert observer.get(ChannelHumanMember, (channel_id, reader_email)) is None
    assert client.get(location, headers=reader, params=query).status_code == 404
    assert saved(client.get(location, headers=owner, params=query)) == link
