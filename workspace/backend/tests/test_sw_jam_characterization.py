"""Jam relocation at the Sharing and Workspace baseline."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Channel, Node, ThreadGuestLink, Workspace
from tests.characterization_helpers import published_share, saved, sign_in  # noqa: F401
from tests.test_share_links import _import, _join_as
from tests.test_visibility import no_push  # noqa: F401


def test_only_the_final_relocation_accept_retires_the_source(client, engine, workspace, sign_in, no_push):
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
    with Session(engine) as observer:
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
    with Session(engine) as observer:
        source = observer.get(Workspace, data["workspaceId"])
        assert source.status != "deleted"
        assert source.password_hash == data["token"]
        assert first["token"] == observer.get(Node, relocations[names[0]]["node_id"]).token
    assert accept(names[0]).status_code == 404

    last = saved(accept(names[1]))
    with Session(engine) as observer:
        source = observer.get(Workspace, data["workspaceId"])
        assert source.status == "deleted"
        assert source.password_hash != data["token"]
        assert last["token"] == observer.get(Node, relocations[names[1]]["node_id"]).token
    assert accept(names[1]).status_code in (403, 404)
