"""Move a shared conversation into a Workspace and hand over its agents."""

from collections.abc import Callable
from dataclasses import dataclass, replace
import logging
import secrets
from typing import Protocol
from uuid import uuid4

from app.business.conversations import Message, UnitOfWork
from app.business.guest_links import LinkError
from app.business.network_events import AgentCommand, AgentCommands

logger = logging.getLogger("app.services.guest_links")
RELOCATE_CAPABILITY = "relocate"


@dataclass(frozen=True)
class MoveWorkspace:
    id: str
    slug: str
    name: str
    deleted: bool


@dataclass(frozen=True)
class MoveRoom:
    id: str
    workspace: str
    name: str
    title: str | None
    master_agent: str | None
    last_event_at: int | None


@dataclass(frozen=True)
class MoveAgent:
    name: str
    display_name: str | None
    type: str | None
    capabilities: tuple[str, ...]
    session_id: str | None
    guest_owned: bool


@dataclass(frozen=True)
class MoveRoomDraft:
    title: str | None
    master_agent: str | None
    last_event_at: int | None
    owner: str
    visibility: str
    response_mode: str


@dataclass(frozen=True)
class Relocation:
    id: str
    agent: str
    node_id: str
    session_id: str | None
    accepted: bool = False


@dataclass(frozen=True)
class MoveDestination:
    workspace: MoveWorkspace
    name: str
    title: str | None
    relocations: tuple[Relocation, ...]


@dataclass(frozen=True)
class RelocationState:
    workspace: str | None
    slug: str | None
    agents: tuple[Relocation, ...]


@dataclass(frozen=True)
class RelocationReceipt:
    workspace: str | None
    slug: str | None
    token: str
    agent: str


class GuestRelocations(Protocol):
    # [DRIVEN-PORT]: GuestRelocations.target(reference)
    def target(self, reference: str) -> MoveWorkspace | None:
        """Concept: a shared conversation's destination and launcher handovers.
        Contract: finds the target Workspace by id or slug, with whether it is deleted, or None.
        """

    # [DRIVEN-PORT]: GuestRelocations.role(target, mover)
    def role(self, target: str, mover: str) -> str | None:
        """Concept: a shared conversation's destination and launcher handovers.
        Contract: reads the mover's role in the target, or None.
        """

    # [DRIVEN-PORT]: GuestRelocations.roster(room)
    def roster(self, room: MoveRoom) -> list[MoveAgent]:
        """Concept: a shared conversation's destination and launcher handovers.
        Contract: reads the non-removed agents attached to the source room, each with whether a guest owns
        it.
        """

    # [DRIVEN-PORT]: GuestRelocations.name_taken(target, agent)
    def name_taken(self, target: str, agent: str) -> bool:
        """Concept: a shared conversation's destination and launcher handovers.
        Contract: answers whether the target has an agent of this name that has not been removed.
        Not guaranteed: that the name stays free after the read.
        """

    # [DRIVEN-PORT]: GuestRelocations.stage_destination(room, target, agents)
    def stage_destination(
        self, room: MoveRoomDraft, target: MoveWorkspace, agents: list[MoveAgent],
    ) -> MoveDestination:
        """Concept: a shared conversation's destination and launcher handovers.
        Contract: stages and flushes the private destination room in the target, the owner's membership,
        and for each agent its Workspace membership, its room membership and a node with a new credential.
        It returns the destination with one handover per agent.
        Not guaranteed: that the staged change commits.
        """

    # [DRIVEN-PORT]: GuestRelocations.source_history(room)
    def source_history(self, room: MoveRoom) -> list[Message]:
        """Concept: a shared conversation's destination and launcher handovers.
        Contract: reads the original room's history, oldest first, as the service.
        """

    # [DRIVEN-PORT]: GuestRelocations.move_links(room, destination)
    def move_links(self, room: MoveRoom, destination: MoveDestination) -> None:
        """Concept: a shared conversation's destination and launcher handovers.
        Contract: stages repointing the room's existing links at the destination so their URLs and guests
        follow.
        """

    # [DRIVEN-PORT]: GuestRelocations.record_move(source, destination)
    def record_move(self, source: str, destination: MoveDestination) -> None:
        """Concept: a shared conversation's destination and launcher handovers.
        Contract: stages the destination and the agent handovers on the source Workspace's settings.
        """

    # [DRIVEN-PORT]: GuestRelocations.relocation_state(source)
    def relocation_state(self, source: str) -> RelocationState:
        """Concept: a shared conversation's destination and launcher handovers.
        Contract: reads the saved destination and handovers from the source Workspace.
        """

    # [DRIVEN-PORT]: GuestRelocations.node_token(node)
    def node_token(self, node: str) -> Callable[[], str] | None:
        """Concept: a shared conversation's destination and launcher handovers.
        Contract: finds the destination node and returns a read of its agent credential for after commit;
        None when the node is not found.
        """

    # [DRIVEN-PORT]: GuestRelocations.save_accept(source, relocation, retire)
    def save_accept(self, source: str, relocation: Relocation, retire: bool) -> None:
        """Concept: a shared conversation's destination and launcher handovers.
        Contract: stages the relocation as accepted on the source Workspace and, with `retire`, marks the
        source deleted and rotates its credential, keeping a hash of the retired one.
        Not guaranteed: that the staged change commits.
        """


class GuestConversationMoves:
    def __init__(
        self, work: UnitOfWork, records: GuestRelocations, append_history: Callable[[Message], None],
        commands: AgentCommands,
    ):
        self.work = work
        self.records = records
        self.append_history = append_history
        self.commands = commands

    def move_guest_conversation(self, mover: str, room: MoveRoom, target_id: str) -> MoveDestination:
        """Stage the move and its commands in one transaction: the destination room, its roster, history
        and guest links (which keep their URLs and guests) and the source launcher's commands commit
        together."""
        target = self.records.target(target_id) if target_id else None
        if target is None or target.deleted or target.id == room.workspace:
            raise LinkError(404, "Workspace not found")
        email = mover.strip().lower()
        if self.records.role(target.id, email) not in ("member", "admin", "owner"):
            raise LinkError(403, "You can add conversations only to workspaces where you're a member")

        agents = [agent for agent in self.records.roster(room) if not agent.guest_owned]
        for agent in agents:
            if RELOCATE_CAPABILITY not in agent.capabilities:
                raise LinkError(409, "Update the OpenAgents launcher on your computer first, then try again.")
            if self.records.name_taken(target.id, agent.name):
                raise LinkError(409, f"That workspace already has an agent named {agent.name}.")

        self.work.open()
        draft = MoveRoomDraft(room.title, room.master_agent, room.last_event_at, email, "private", "passive")
        destination = self.records.stage_destination(draft, target, agents)
        for message in self.records.source_history(room):
            metadata = dict(message.metadata or {})
            metadata["imported_from_event_id"] = message.id
            metadata.pop("_delivery_hash", None)
            source = f"human:{email}" if metadata.get("share_owner") or message.source == "human:owner" else message.source
            self.append_history(replace(
                message, id=str(uuid4()), network_id=target.id, source=source, target=f"channel/{destination.name}",
                payload=dict(message.payload or {}), metadata=metadata,
            ))

        self.records.move_links(room, destination)
        self.records.record_move(room.workspace, destination)
        for relocation in destination.relocations:
            self.commands.append(AgentCommand(
                str(uuid4()), room.workspace, "human:system", f"openagents:{relocation.agent}", 0,
                {"action": "relocate", "relocation_id": relocation.id, "workspace_id": target.id,
                 "slug": target.slug, "name": target.name}, {}, "direct",
            ))
        self.work.write()
        self.work.commit()
        logger.info("share: conversation moved from %s to %s (%d agents)", room.workspace, target.id,
                    len(destination.relocations))
        return destination

    def accept_relocation(
        self, source: str, credential: str | None, token: str | None, agent: str, relocation_id: str,
        session_id: str | None,
    ) -> RelocationReceipt:
        """Hand over an agent's connection once: the launcher collects the new node credential once under
        its recorded session. Only the final acceptance retires the source and rotates its credential."""
        if not token or not secrets.compare_digest(str(token), str(credential or "")):
            raise LinkError(403, "Not allowed")
        state = self.records.relocation_state(source)
        relocation = next((row for row in state.agents if row.id == relocation_id and row.agent == agent), None)
        if relocation is None or relocation.accepted:
            raise LinkError(404, "Unknown or already used relocation")
        if relocation.session_id and relocation.session_id != session_id:
            raise LinkError(403, "Only the running agent can accept this")
        destination_token = self.records.node_token(relocation.node_id)
        if destination_token is None:
            raise LinkError(404, "Unknown relocation")

        self.work.open()
        retire = all(row.accepted for row in state.agents if row is not relocation)
        self.records.save_accept(source, relocation, retire)
        self.work.write()
        self.work.commit()
        return RelocationReceipt(state.workspace, state.slug, destination_token(), agent)
