"""Guest relocation decisions with memory ports."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.business.conversations import Message
from app.business.guest_links import LinkError
from app.business.guest_relocation import (
    GuestConversationMoves, MoveAgent, MoveDestination, MoveRoom, MoveWorkspace, Relocation, RelocationState,
)
from app.services import guest_links, workspace_directory
from tests.unit.test_guest_links import LinkReads

ROOM = MoveRoom("room-id", "jam-workspace", "original-jam", "Review", "pr-reviewer", 4)
TARGET = MoveWorkspace("team-id", "team-slug", "Team", False)
REVIEWER = MoveAgent("pr-reviewer", None, "claude", ("guest_turns", "relocate"), "reviewer-session", False)
WRITER = MoveAgent("test-writer", None, "claude", ("guest_turns", "relocate"), "writer-session", False)


class MemoryRelocation:
    def __init__(self, *, agents=(REVIEWER,), role="owner"):
        self.agents = agents
        self.role_value = role
        self.moved = None
        self.link = (ROOM.workspace, ROOM.name)
        self.messages = []
        self.commands = []
        self.nodes = {}
        self.current_token = "source-token"
        self.deleted = False
        self.operations = GuestConversationMoves(self, self, self.append_history, self)

    def target(self, reference):
        return TARGET if reference == TARGET.id else None

    def role(self, target, mover):
        return self.role_value

    def roster(self, room):
        return self.agents

    def name_taken(self, target, agent):
        return False

    def stage_destination(self, room, target, agents):
        self.new_room = room
        relocations = []
        for agent in agents:
            self.nodes[agent.name] = f"{agent.name}-node-token"
            relocations.append(Relocation(agent.name, agent.name, agent.name, agent.session_id))
        return MoveDestination(target, "moved-jam", room.title, tuple(relocations))

    def source_history(self, room):
        return [
            Message(str(i), room.workspace, "workspace.message.posted", source, f"channel/{room.name}",
                    i, {"content": body}, metadata, "channel")
            for i, (source, body, metadata) in enumerate((
                ("system:share", "intro", {"share_seed": True}),
                ("human:owner", "sample", {"share_owner": True}),
                ("openagents:pr-reviewer", "answer", {"share_seed": True}),
                ("human:guest-maya@guest.invalid", "a comment before the move", {"guest": {"name": "Maya"}}),
            ))
        ]

    def append_history(self, message):
        self.messages.append(message)

    def move_links(self, room, destination):
        assert self.link == (room.workspace, room.name)
        self.link = (destination.workspace.id, destination.name)

    def record_move(self, source, destination):
        self.moved = destination

    def append(self, command):
        self.commands.append(command)
        return command

    def relocation_state(self, source):
        moved = self.moved
        return RelocationState(moved.workspace.id, moved.workspace.slug, moved.relocations)

    def node_token(self, node):
        return lambda: self.nodes[node]

    def save_accept(self, source, relocation, retire):
        self.moved = replace(self.moved, relocations=tuple(
            replace(current, accepted=True) if current.id == relocation.id else current
            for current in self.moved.relocations
        ))
        if retire:
            self.deleted = True
            self.current_token = "retired-token"

    def open(self):
        pass

    def write(self):
        pass

    def commit(self):
        pass

    def move(self, mover="alex@acme.test"):
        return self.operations.move_guest_conversation(mover, ROOM, TARGET.id)

    def accept(self, agent, session):
        return self.operations.accept_relocation(
            ROOM.workspace, self.current_token, "source-token", agent.name, agent.name, session,
        )


def test_move_copies_history_and_repoints_the_link_and_launcher():
    store = MemoryRelocation()

    moved = store.move()

    assert moved.workspace.slug == TARGET.slug
    assert store.new_room.owner == "alex@acme.test" and store.new_room.response_mode == "passive"
    assert [relocation.agent for relocation in moved.relocations] == ["pr-reviewer"]
    assert len(store.messages) == 4
    assert all(message.network_id == TARGET.id and message.target == f"channel/{moved.name}" for message in store.messages)
    assert any(message.source == "human:alex@acme.test" for message in store.messages)
    assert store.link == (TARGET.id, moved.name)
    command, = store.commands
    assert command.target == "openagents:pr-reviewer"
    assert command.payload["action"] == "relocate" and command.payload["workspace_id"] == TARGET.id
    assert "token" not in command.payload


@pytest.mark.parametrize(("mover", "role", "agents", "status", "message"), [
    pytest.param("eve@acme.test", None, (REVIEWER,), 403, "where you're a member", id="outsider"),
    pytest.param("alex@acme.test", "owner", (replace(REVIEWER, capabilities=("guest_turns",)),),
                 409, "Update", id="old-launcher"),
])
def test_move_requires_a_workspace_member_and_updated_launchers(mover, role, agents, status, message):
    store = MemoryRelocation(agents=agents, role=role)

    with pytest.raises(LinkError, match=message) as refused:
        store.move(mover)

    assert refused.value.status == status


def test_relocation_rejects_a_different_launcher_session():
    store = MemoryRelocation()
    store.move()

    with pytest.raises(LinkError) as refused:
        store.accept(REVIEWER, "wrong")

    assert refused.value.status == 403


def test_only_the_final_relocation_retires_the_old_owner_credential():
    store = MemoryRelocation(agents=(REVIEWER, WRITER))
    store.move()

    first = store.accept(REVIEWER, REVIEWER.session_id)
    assert first.token == store.nodes[REVIEWER.name]
    assert not store.deleted and store.current_token == "source-token"
    with pytest.raises(LinkError) as replay:
        store.accept(REVIEWER, REVIEWER.session_id)
    assert replay.value.status == 404

    final = store.accept(WRITER, WRITER.session_id)
    assert final.token == store.nodes[WRITER.name]
    assert store.deleted and store.current_token != "source-token"
    with pytest.raises(LinkError) as replay:
        store.accept(WRITER, WRITER.session_id)
    assert replay.value.status in (403, 404)


def test_a_moved_owner_link_points_to_the_destination_room(monkeypatch):
    moved = {"slug": TARGET.slug, "channel": "moved-jam", "workspaceId": TARGET.id}
    owner_token = "source-token"
    workspace = SimpleNamespace(
        settings={"openagents_share": {"moved_to": moved, "retired_token_hash": guest_links._sha("owner:" + owner_token)}},
        password_hash="retired-token", status="deleted",
    )
    monkeypatch.setattr(workspace_directory, "resolve_workspace", lambda db, network: workspace)

    with pytest.raises(LinkError) as retired:
        guest_links.owner_room(None, ROOM.workspace, owner_token)

    assert retired.value.status == 410
    assert retired.value.data == {"movedTo": {"slug": TARGET.slug, "channel": "moved-jam"}}


def test_guest_description_hides_the_destination_workspace_name(monkeypatch):
    links = LinkReads()
    read_facts = links.describe_facts
    monkeypatch.setattr(links, "describe_facts", lambda link, guest: replace(
        read_facts(link, guest), workspace_name=TARGET.name, share_workspace=False,
    ))

    description = links.reads.describe("token", lambda: None, None)

    assert description.workspace_name == "Shared by Alex"
