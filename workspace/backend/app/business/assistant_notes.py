"""Choose an assistant and hand it a private note about a room message."""

from dataclasses import dataclass, replace
from functools import partial
from typing import Protocol

from app.business.access import Principal, role_at_least
from app.business.conversations import AssistantNotes, AsyncEffect, Delivery, Message, UnitOfWork
from app.business.rooms import RoomStore
from app.business.shared_facts import Access, Agent, Agents, Messages, Room


ASSISTANTS = "assistant_agents"


class AssistantNoteRefused(ValueError):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status


@dataclass(frozen=True)
class AssistantNote:
    id: str
    room: str
    source_room: str
    source_id: str
    owner: str
    agent: str
    created: int
    expires: int
    confirm_on_completion: bool = False


@dataclass(frozen=True)
class AssistantNoteDraft:
    source: Message
    agent: Agent
    owner: str
    text: str

    def message(self, note: AssistantNote) -> Message:
        return Message(
            id=note.id, network_id=self.source.network_id, type="workspace.message.posted",
            source=f"human:{note.owner}", target=f"channel/{note.room}",
            timestamp=note.created,
            payload={"content": self.text, "message_type": "chat", "sender_email": note.owner},
            metadata={"target_agents": [note.agent], "acting_for": note.owner},
            visibility="channel",
        )

    def marked_source(self, note: AssistantNote) -> Message:
        metadata = self.source.metadata or {}
        entries = metadata.get(ASSISTANTS) or {}
        chip = {"display_name": self.agent.display_name or note.agent,
                "delivered": False, "pending_until": note.expires}
        return replace(self.source, metadata={**metadata, ASSISTANTS: {**entries, note.agent: chip}})


class AssistantNotePort(Protocol):
    # [DRIVING-PORT]: AssistantNotePort.assistant_candidates(viewer, message_id)
    def assistant_candidates(self, viewer: Principal, message_id: str) -> list[Agent]:
        """Use case: D3.1.
        Concept: the person's own bots that can take a note about a room message.
        Contract: returns the agents of the message's room that the viewer owns, that are not removed and
        not guests, that can receive notes, and that do not already hold a delivered or live note on this
        message. It opens no unit of work and takes no lock. It refuses a viewer who is not a signed-in
        member (403) and a message that is not a chat message of a room the viewer may see (404).
        """

    # [DRIVING-PORT]: AssistantNotePort.hand_to_assistant(viewer, message_id, agent, note)
    def hand_to_assistant(self, viewer: Principal, message_id: str, agent: str, note: str) -> Message:
        """Use case: D3.2.
        Concept: a note that hands a room message to the person's own assistant.
        Contract: in one unit of work, locks the source message, saves the note with its mark on the source
        message, commits, and delivers the note to the agent after the commit. It returns the source
        message with the mark; Boundary publishes the changed source. The note has no room-post effects.
        It checks in this order: Workspace membership; the source, read fresh under its lock (a direct,
        recalled, routing or approval message is refused as `assistant_candidates` refuses it); the
        selected agent (403 unless it is one of the viewer's eligible bots in the room); the delivered mark
        (409 for a message already handed to that agent); the live slot (503 when the note store cannot
        reserve the note); and last the note text (422 when empty).
        Not guaranteed: that the delivery after the commit reaches the agent.
        """


class AssistantNoteOperations:
    def __init__(self, work: UnitOfWork, notes: AssistantNotes, messages: Messages, rooms: RoomStore,
                 agents: Agents, access: Access, delivery: Delivery):
        self.work = work
        self.notes = notes
        self.messages = messages
        self.rooms = rooms
        self.agents = agents
        self.access = access
        self.delivery = delivery

    def assistant_candidates(self, viewer: Principal, message_id: str) -> list[Agent]:
        source, room, owner = self._source(viewer, message_id, lock=False)
        return [agent for agent in self._eligible(room, owner)
                if not self._occupied(source, agent.agent_name)]

    def hand_to_assistant(self, viewer: Principal, message_id: str, agent: str, note: str) -> Message:
        self.work.open()
        try:
            source, room, owner = self._source(viewer, message_id, lock=True)
            member = next((candidate for candidate in self._eligible(room, owner)
                           if candidate.agent_name == agent), None)
            if member is None:
                raise AssistantNoteRefused(403, "Choose your bot from this room")
            if self._occupied(source, agent):
                raise AssistantNoteRefused(409, "This message was already sent to that bot")
            if not note.strip():
                raise AssistantNoteRefused(422, "Enter a note")
            draft = AssistantNoteDraft(source, member, owner, note)
            saved = self.notes.save(draft)
            if saved is None:
                raise AssistantNoteRefused(503, "Virtual rooms are temporarily unavailable")
            self.work.after_commit(AsyncEffect(partial(self.delivery.deliver, draft.message(saved))))
            self.work.commit()
            return draft.marked_source(saved)
        except Exception:
            self.work.rollback()
            raise

    def _source(self, viewer: Principal, message_id: str, *, lock: bool) -> tuple[Message, Room, str]:
        if not viewer.is_human or not viewer.email or not role_at_least(viewer.role, "member"):
            raise AssistantNoteRefused(403, "Only workspace members can send a note")
        source = self.messages.get(message_id, lock=lock)
        metadata = (source.metadata or {}) if source else {}
        if (source is None or source.type != "workspace.message.posted"
                or not source.target.startswith("channel/") or source.visibility == "direct"
                or (source.payload or {}).get("message_type", "chat") != "chat"
                or any(metadata.get(key) for key in ("recalled", "routing_assignment", "approval", "approval_id"))):
            raise AssistantNoteRefused(404, "Room message not found")
        room = self.rooms.room(source.target.removeprefix("channel/"))
        if room is None or room.status in (None, "deleted") or not self.access.can_view_room(viewer, room):
            raise AssistantNoteRefused(404, "Room message not found")
        return source, room, viewer.email.lower()

    def _eligible(self, room: Room, owner: str) -> list[Agent]:
        owned = []
        for name in self.rooms.agent_names(room.id):
            agent = self.agents.agent(name)
            if agent is not None and agent.owner_email == owner and agent.status not in (None, "removed") and not agent.guest:
                owned.append(agent)
        reachable = self.notes.reachable([agent.agent_name for agent in owned])
        return [agent for agent in owned if agent.agent_name in reachable]

    def _occupied(self, source: Message, agent: str) -> bool:
        chip = ((source.metadata or {}).get(ASSISTANTS) or {}).get(agent)
        return bool(chip and chip.get("delivered")) or self.notes.live(source.id, agent) is not None
