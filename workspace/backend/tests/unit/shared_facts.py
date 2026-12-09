"""Memory adapters for the shared Workspace facts."""

from collections.abc import Iterable

from app.business.access import Principal
from app.business.conversations import Message
from app.business.room_names import is_assistant_room
from app.business.shared_facts import Agent, Room
from app.business.sharing import acts_as_agent


def room_value(name: str, **fields) -> Room:
    values = dict(name=name, id=name, title=None, title_manually_set=False, status="active",
                  visibility="public", personal=False, owner_email=None, master_agent=None,
                  director_email=None, members_can_add_agents=False, service_id=None,
                  response_mode="proactive", orchestration_mode="free", orchestration_instruction=None,
                  agents=(), created_at=None, last_event_at=None)
    return Room(**(values | fields))


def agent_value(name: str, **fields) -> Agent:
    values = dict(agent_name=name, display_name=None, agent_type=None, status="online",
                  owner_email=None, purpose=None, guest=False, builtin_assistant=False, capabilities=())
    return Agent(**(values | fields))


class MemoryRooms:
    def __init__(self, rooms: Iterable[Room] = ()):
        self.rooms = {room.name: room for room in rooms}

    def room(self, name: str, *, lock: bool = False) -> Room | None:
        return self.rooms.get(name)


class MemoryAgents:
    def __init__(self, agents: Iterable[Agent] = ()):
        self.agents = {agent.agent_name: agent for agent in agents}

    def agent(self, name: str, *, lock: bool = False) -> Agent | None:
        return self.agents.get(name)

    def builtin_assistant(self) -> bool:
        agent = self.agents.get("yumi")
        return agent is not None and agent.builtin_assistant


class MemoryMessages:
    def __init__(self, messages: Iterable[Message] = ()):
        self.messages = {message.id: message for message in messages}

    def get(self, message_id: str, *, lock: bool = False) -> Message | None:
        message = self.messages.get(message_id)
        if message is not None and message.target.startswith("channel/") and is_assistant_room(message.target[8:]):
            return None
        return message


_PRINCIPAL_FIELDS = ("kind", "email", "role", "agent_name", "owner_email")


def same_viewer(left, right) -> bool:
    """Viewers match by the fields the access rule reads, as the PostgreSQL adapter decides, not by identity."""
    if left == right:
        return True
    return (isinstance(left, Principal) and isinstance(right, Principal)
            and all(getattr(left, name) == getattr(right, name) for name in _PRINCIPAL_FIELDS))


class MemoryAccess:
    def __init__(self):
        self.viewable_rooms: set[tuple[Principal, str]] = set()
        self.hidden: dict[Principal, frozenset[str]] = {}
        self.usable_agents: set[tuple[Principal, str]] = set()
        self.room_shared_agents: set[tuple[Principal, str]] = set()

    @staticmethod
    def _holds(entries, viewer, name) -> bool:
        return any(same_viewer(held, viewer) and held_name == name for held, held_name in entries)

    def can_view_room(self, viewer: Principal, room: Room) -> bool:
        return viewer.machine or self._holds(self.viewable_rooms, viewer, room.name)

    def hidden_rooms(self, viewer: Principal) -> frozenset[str]:
        if viewer.machine:
            return frozenset()
        return next((names for held, names in self.hidden.items() if same_viewer(held, viewer)), frozenset())

    def can_use_agent(self, viewer: Principal, agent: Agent, *, room_sharing: bool = True) -> bool:
        name = agent.agent_name
        return (acts_as_agent(viewer.kind, viewer.agent_name, name) or self._holds(self.usable_agents, viewer, name)
                or (room_sharing and self._holds(self.room_shared_agents, viewer, name)))
