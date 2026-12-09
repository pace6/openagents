"""Jam storage and lock boundaries at the Sharing/Workspace P1 baseline."""

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Channel, EventRecord, Node, ThreadGuest, ThreadGuestLink, ThreadGuestRequest, Workspace, WorkspaceMember,
)
from app.services.guest_links import GUEST_POSTS_PER_HOUR
from tests.characterization_helpers import join_share_guest, published_share, saved, share_token, sign_in  # noqa: F401
from tests.postgres_helpers import pg  # noqa: F401
from tests.sw_characterization_helpers import requests_wait_in_order
from tests.test_approval_characterization_postgres import reject_write
from tests.test_share_links import _import, _join, _join_as
from tests.test_visibility import no_push  # noqa: F401


def guest_room(client, *, owner_approval=False):
    data = published_share(client)
    _join(client, data, ["guest_turns"])
    owner = {"X-Workspace-Token": data["token"]}
    if owner_approval:
        saved(client.patch(f"/v1/guest-links/{data['link']['id']}", headers=owner,
                           params={"network": data["workspaceId"]}, json={"approval_mode": "owner"}))
    token = share_token(data)
    guest = join_share_guest(client, token)
    return data, owner, guest, f"/v1/guest-links/public/{token}/messages"


def guest_request(client, path, guest, content="@pr-reviewer Review this"):
    return client.post(path, headers={"X-Guest-Session": guest["session"]}, json={"content": content})


def jam_events(workspace, metadata_key, metadata_value):
    return select(EventRecord).where(EventRecord.network_id == workspace,
                                    EventRecord.metadata_[metadata_key].as_string() == metadata_value)


def test_held_post_survives_a_request_insert_failure(client, pg, no_push):
    """characterization; split in P2–P4."""
    data, _, guest, path = guest_room(client, owner_approval=True)
    link = data["link"]["id"]
    content = "@pr-reviewer Hold this"
    with reject_write(pg, "thread_guest_requests", "NEW.status = 'pending'"), TestClient(
        client.app, raise_server_exceptions=False,
    ) as broken:
        assert guest_request(broken, path, guest, content).status_code == 500

    with Session(pg) as observer:
        posts = observer.scalars(select(EventRecord).where(EventRecord.network_id == data["workspaceId"],
                                                           EventRecord.payload["content"].as_string() == content)).all()
        held, = posts
        assert held.metadata_["target_agents"] == ["__no_response__"]
        assert held.metadata_["share_request"]["status"] == "pending"
        assert observer.scalar(select(ThreadGuestRequest).where(ThreadGuestRequest.link_id == link)) is None
        assert observer.get(ThreadGuestLink, link).post_window_count == 1


@pytest.mark.parametrize("checkpoint", ["release", "receipt"])
def test_guest_decision_and_release_have_separate_commits(client, pg, no_push, checkpoint):
    """characterization; split in P2–P4."""
    data, owner, guest, path = guest_room(client, owner_approval=True)
    held = saved(guest_request(client, path, guest))
    request_id = held["metadata"]["share_request"]["id"]
    route = f"/v1/guest-links/jam/requests/{request_id}"
    query = {"network": data["slug"]}
    target = (
        ("events", "NEW.metadata ? 'share_released_from'", "INSERT")
        if checkpoint == "release"
        else ("thread_guest_requests", "OLD.released_event_id IS NULL AND NEW.released_event_id IS NOT NULL", "UPDATE")
    )
    with reject_write(pg, target[0], target[1], operation=target[2]), TestClient(
        client.app, raise_server_exceptions=False,
    ) as broken:
        failed = broken.post(route, params=query, headers=owner, json={"decision": "approve"})
        assert failed.status_code == 500

    with Session(pg) as observer:
        request = observer.get(ThreadGuestRequest, request_id)
        assert (request.status, request.released_event_id) == ("approved", None)
        notices = observer.scalars(select(EventRecord).where(
            EventRecord.network_id == data["workspaceId"],
            EventRecord.metadata_["share_request_update"]["id"].as_string() == request_id,
        )).all()
        notice, = notices
        assert notice.metadata_["share_request_update"]["status"] == "approved"
        released = observer.scalars(jam_events(data["workspaceId"], "share_released_from", held["id"])).all()
        if checkpoint == "release":
            assert released == []
        else:
            message, = released
            assert message.payload["content"] == held["payload"]["content"]
    assert client.post(route, params=query, headers=owner, json={"decision": "approve"}).status_code == 409


def test_multi_field_guest_settings_patch_keeps_the_first_committed_change(client, pg, no_push):
    """characterization; split in P2–P4."""
    data = published_share(client)
    link_id = data["link"]["id"]
    with reject_write(pg, "thread_guest_links", "OLD.can_post AND NOT NEW.can_post", operation="UPDATE"), TestClient(
        client.app, raise_server_exceptions=False,
    ) as broken:
        result = broken.patch(
            f"/v1/guest-links/{link_id}", params={"network": data["workspaceId"]},
            headers={"X-Workspace-Token": data["token"]}, json={"approval_mode": "owner", "can_post": False},
        )
        assert result.status_code == 500

    with Session(pg) as observer:
        saved_link = observer.get(ThreadGuestLink, link_id)
        assert (saved_link.approval_mode, saved_link.can_post) == ("owner", True)


def test_two_guest_posts_compete_for_the_last_quota_charge(client, pg, no_push):
    """characterization; split in P2–P4."""
    data, _, guest, path = guest_room(client)
    link = data["link"]["id"]
    with Session(pg) as writer:
        visitor = writer.scalars(select(ThreadGuest).where(ThreadGuest.link_id == link)).one()
        visitor.post_window_started_at = datetime.now(timezone.utc)
        visitor.post_window_count = GUEST_POSTS_PER_HOUR - 1
        writer.commit()

    def send(content):
        with TestClient(client.app) as request:
            return guest_request(request, path, guest, content)

    first, second = requests_wait_in_order(
        pg, ("FROM thread_guests", "FOR NO KEY UPDATE"),
        lambda: send("Last allowed guest post"), lambda: send("Contending guest post"),
    )
    posted = saved(first)
    assert second.status_code == 429
    with Session(pg) as observer:
        visitor = observer.scalars(select(ThreadGuest).where(ThreadGuest.link_id == link)).one()
        assert visitor.post_window_count == GUEST_POSTS_PER_HOUR
        assert observer.get(ThreadGuestLink, link).post_window_count == 1
        rows = observer.scalars(select(EventRecord).where(
            EventRecord.network_id == data["workspaceId"],
            EventRecord.payload["content"].as_string().in_(["Last allowed guest post", "Contending guest post"]),
        )).all()
        assert [row.id for row in rows] == [posted["id"]]


def test_guest_post_insert_failure_rolls_back_the_quota_charge(client, pg, no_push):
    """characterization; split in P2–P4."""
    data, _, guest, path = guest_room(client, owner_approval=True)
    content = "@pr-reviewer Reject this before staging"
    with reject_write(pg, "events", "NEW.payload->>'content' = '@pr-reviewer Reject this before staging'"), TestClient(
        client.app, raise_server_exceptions=False,
    ) as broken:
        assert guest_request(broken, path, guest, content).status_code == 500

    with Session(pg) as observer:
        link = observer.get(ThreadGuestLink, data["link"]["id"])
        visitor = observer.scalars(select(ThreadGuest).where(ThreadGuest.link_id == link.id)).one()
        assert (visitor.post_window_count, link.post_window_count) == (0, 0)
        assert observer.scalar(select(EventRecord).where(
            EventRecord.network_id == data["workspaceId"],
            EventRecord.payload["content"].as_string() == content,
        )) is None
        assert observer.scalar(select(ThreadGuestRequest).where(ThreadGuestRequest.link_id == link.id)) is None


def test_competing_owner_decisions_save_one_notice_and_release(client, pg, no_push):
    """characterization; split in P2–P4."""
    data, owner, guest, path = guest_room(client, owner_approval=True)
    held = saved(guest_request(client, path, guest))
    request_id = held["metadata"]["share_request"]["id"]
    route = f"/v1/guest-links/jam/requests/{request_id}"

    def decide(decision):
        with TestClient(client.app) as request:
            return request.post(route, params={"network": data["slug"]}, headers=owner, json={"decision": decision})

    approved, declined = requests_wait_in_order(
        pg, ("FROM thread_guest_requests", "FOR UPDATE"),
        lambda: decide("approve"), lambda: decide("decline"),
    )
    assert approved.status_code == 200
    assert declined.status_code == 409

    with Session(pg) as observer:
        request = observer.get(ThreadGuestRequest, request_id)
        assert request.status == "approved"
        released, = observer.scalars(jam_events(data["workspaceId"], "share_released_from", held["id"])).all()
        assert request.released_event_id == released.id
        notice, = observer.scalars(select(EventRecord).where(
            EventRecord.network_id == data["workspaceId"],
            EventRecord.metadata_["share_request_update"]["id"].as_string() == request_id,
        )).all()
        assert notice.metadata_["share_request_update"]["status"] == "approved"


def test_relocation_command_failure_keeps_the_link_and_placement_in_the_source(
    client, pg, workspace, sign_in, no_push,
):
    """characterization; split in P2–P4."""
    data = published_share(client)
    _join(client, data, ["guest_turns", "relocate"])
    guest = join_share_guest(client, share_token(data))
    original = saved(guest_request(
        client, f"/v1/guest-links/public/{share_token(data)}/messages", guest, "Keep this in the source",
    ))
    owner = sign_in(workspace, "move-owner", "owner")
    with reject_write(pg, "events", "NEW.payload->>'action' = 'relocate'"), TestClient(
        client.app, raise_server_exceptions=False,
    ) as broken:
        assert _import(broken, data, workspace["id"], owner["Authorization"]).status_code == 500

    with Session(pg) as observer:
        link = observer.get(ThreadGuestLink, data["link"]["id"])
        assert link.workspace_id == data["workspaceId"]
        assert observer.get(EventRecord, original["id"]).target == f"channel/{link.channel_name}"
        assert observer.get(Workspace, data["workspaceId"]).settings["openagents_share"].get("moved_to") is None
        assert observer.get(WorkspaceMember, (workspace["id"], "pr-reviewer")) is None
        assert observer.scalar(select(Node).where(Node.workspace_id == workspace["id"])) is None
        assert observer.scalar(select(Channel).where(
            Channel.workspace_id == workspace["id"], Channel.name.like("share-%"),
        )) is None
        assert observer.scalar(select(EventRecord).where(
            EventRecord.network_id == workspace["id"],
            EventRecord.metadata_["imported_from_event_id"].as_string() == original["id"],
        )) is None


def test_only_the_final_relocation_accept_retires_the_source(client, pg, workspace, sign_in, no_push):
    """characterization; split in P2–P4."""
    data = published_share(client)
    owner_token = {"X-Workspace-Token": data["token"]}
    saved(client.post(
        "/v1/guest-links/jam/agents", params={"network": data["slug"]},
        headers=owner_token, json={"name": "test-writer", "type": "claude"},
    ))
    names = ("pr-reviewer", "test-writer")
    sessions = {
        name: saved(_join_as(client, data, name, data["token"], ["guest_turns", "relocate"]))["session_id"]
        for name in names
    }
    owner = sign_in(workspace, "final-owner", "owner")
    moved = saved(_import(client, data, workspace["id"], owner["Authorization"]))
    with Session(pg) as observer:
        source = observer.get(Workspace, data["workspaceId"])
        relocations = {row["agent"]: row for row in source.settings["openagents_share"]["relocations"]}
        assert set(relocations) == set(names)
        link = observer.get(ThreadGuestLink, data["link"]["id"])
        assert (link.workspace_id, link.channel_name) == (workspace["id"], moved["channel"]["name"])
        channel = observer.scalar(select(Channel).where(
            Channel.workspace_id == workspace["id"], Channel.name == link.channel_name,
        ))
        assert channel.response_mode == "passive"

    def accept(name):
        return client.post("/v1/guest-links/relocation/accept", headers=owner_token, json={
            "network": data["workspaceId"], "agent_name": name, "relocation_id": relocations[name]["id"],
            "session_id": sessions[name],
        })

    first = saved(accept(names[0]))
    with Session(pg) as observer:
        source = observer.get(Workspace, data["workspaceId"])
        assert source.status != "deleted"
        assert source.password_hash == data["token"]
        assert first["token"] == observer.get(Node, relocations[names[0]]["node_id"]).token
    assert accept(names[0]).status_code == 404

    last = saved(accept(names[1]))
    with Session(pg) as observer:
        source = observer.get(Workspace, data["workspaceId"])
        assert source.status == "deleted"
        assert source.password_hash != data["token"]
        assert last["token"] == observer.get(Node, relocations[names[1]]["node_id"]).token
    assert accept(names[1]).status_code in (403, 404)
