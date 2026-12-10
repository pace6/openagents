"""Plan and read work delegated to a person's Workspace agents."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.business.access import Principal
from app.business.conversations import ConversationReadPort, Poll, dm_privacy_addresses
from app.business.rooms import RoomCreation
from app.business.shared_facts import Access, Rooms


MAX_TASK_CHARS = 20000
MESSAGE_PREVIEW_CHARS = 4000
WORKING_WINDOW_MS = 3 * 60 * 1000


class HubError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class HubAgent:
    name: str
    status: str


@dataclass(frozen=True)
class Delegation:
    room: RoomCreation
    payload: dict
    agents: tuple[str, ...]
    offline_agents: tuple[str, ...]

    @property
    def note(self) -> str:
        if self.offline_agents:
            return ("These agents are offline and will pick the task up when they come back online: "
                    + ", ".join(self.offline_agents))
        return "The agents are working on it. Check back with check_thread."


@dataclass(frozen=True)
class Reply:
    thread: str
    payload: dict


@dataclass(frozen=True)
class HubMessage:
    id: str
    sender: str
    kind: str
    type: str
    content: str
    attachments: tuple[str | None, ...]
    time: int


@dataclass(frozen=True)
class ThreadState:
    thread: str
    title: str | None
    state: str
    messages: tuple[HubMessage, ...]


@dataclass(frozen=True)
class HubThread:
    thread: str
    title: str | None
    created_at: datetime | None


class HubFacts(Protocol):
    # [DRIVEN-PORT]: HubFacts.usable_agents(person)
    def usable_agents(self, person: str) -> tuple[HubAgent, ...]:
        """Concept: the person's agent directory and the rooms they started.
        Contract: returns the Workspace's agents that are not removed and not hidden from the person, each
        with its current status, or "unknown" when it has none. No lock.
        Not guaranteed: that an agent the person may use is online or available for a new thread.
        """

    # [DRIVEN-PORT]: HubFacts.started_rooms(person, limit)
    def started_rooms(self, person: str, limit: int) -> tuple[HubThread, ...]:
        """Concept: the person's agent directory and the rooms they started.
        Contract: returns the rooms the person created that are not deleted, newest first and up to the
        limit. No lock.
        """


class AgentHubPort(Protocol):
    # [DRIVING-PORT]: AgentHubPort.plan_delegation(person, task, agents, title, via)
    def plan_delegation(self, person: str, task: str, agents: tuple[str, ...], title: str | None,
                        via: str) -> Delegation:
        """Use case: G5.1.
        Concept: a task a person delegates to their agents from another app.
        Contract: plans the room and the message: the room's title, with the named agents as participants
        and the first as master, and the task with a mention of each agent it does not already mention,
        checked against the person's agent directory. It returns the plan with the named agents and those
        that are not online. It writes nothing and opens no unit of work; Boundary creates the room, which
        commits before the task is posted, and posts the task through the shared room entry, with the same
        credential, room visibility and posting checks as an ordinary room post. Boundary formats the
        thread URL. It refuses an empty or too long task
        (HubError) and an agent the person may not use (HubError 404).
        """

    # [DRIVING-PORT]: AgentHubPort.plan_reply(person, thread, content, agents, via)
    def plan_reply(self, person: str, thread: str, content: str, agents: tuple[str, ...], via: str) -> Reply:
        """Use case: G5.3.
        Concept: a person's reply in a thread from another app.
        Contract: plans the message for the thread, with a mention of each named agent the content does not
        already mention. It writes nothing and opens no unit of work; Boundary posts the reply. It refuses
        an empty or too long content (HubError), a thread the Workspace does not have (HubError 404) and an
        agent the person may not use (HubError 404).
        """

    # [DRIVING-PORT]: AgentHubPort.check_thread(viewer, thread, limit)
    def check_thread(self, viewer: Principal, thread: str, limit: int) -> ThreadState:
        """Use case: G5.2.
        Concept: the state of a thread a person follows from another app.
        Contract: reads the room's latest messages through `ConversationReadPort.read_room` and returns
        the room's title, its last chat and status messages up to the limit, and its state: working while
        an agent's progress is newer than its last reply and inside the progress window, replied when the
        last agent reply is at least as recent as the last human message, and otherwise waiting. It refuses
        a thread the Workspace does not have (HubError 404) and a room hidden from the viewer.
        """

    # [DRIVING-PORT]: AgentHubPort.list_threads(person, limit)
    def list_threads(self, person: str, limit: int) -> tuple[HubThread, ...]:
        """Use case: G5.4.
        Concept: the threads a person started.
        Contract: returns the rooms the person created that are not deleted, newest first, up to the limit
        held between 1 and 100. It opens no unit of work.
        """


def _task(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise HubError("The task is empty")
    if len(text) > MAX_TASK_CHARS:
        raise HubError(f"The task is longer than {MAX_TASK_CHARS} characters")
    return text


def _message_payload(person: str, content: str, agents: tuple[str, ...], via: str) -> dict:
    payload = {
        "content": content,
        "sender_type": "human",
        "sender_id": person,
        "sender_email": person,
        "hub_client": via,
    }
    if agents:
        payload["mentions"] = list(agents)
    return payload


class AgentHub:
    def __init__(self, rooms: Rooms, facts: HubFacts, access: Access, reads: ConversationReadPort,
                 clock: Callable[[], int]):
        self.rooms = rooms
        self.facts = facts
        self.access = access
        self.reads = reads
        self.clock = clock

    def _agents(self, person, requested):
        names = tuple(dict.fromkeys(
            name.strip().removeprefix("@").removeprefix("openagents:") for name in requested if name and name.strip()
        ))
        if names:
            known = {agent.name: agent for agent in self.facts.usable_agents(person)}
            missing = [name for name in names if name not in known]
            if missing:
                available = ", ".join(known) or "none"
                raise HubError(f"Unknown agent(s): {', '.join(missing)}. Available: {available}", 404)
        return names

    def _room(self, thread):
        room = self.rooms.room(thread)
        if room is None:
            raise HubError(f"No thread '{thread}' in this workspace", 404)
        return room

    def plan_delegation(self, person, task, agents, title, via):
        task = _task(task)
        names = self._agents(person, agents)
        offline = ()
        if names:
            status = {agent.name: agent.status for agent in self.facts.usable_agents(person)}
            offline = tuple(name for name in names if status.get(name) != "online")
        room: RoomCreation = {"title": (title or "").strip()[:120] or f"Via {via}: {task[:60]}"}
        if names:
            room.update(participants=list(names), master=names[0])
        mentions = " ".join(f"@{name}" for name in names)
        content = f"{mentions} {task}" if mentions and not all(f"@{name}" in task for name in names) else task
        return Delegation(room, _message_payload(person, content, names, via), names, offline)

    def plan_reply(self, person, thread, content, agents, via):
        content = _task(content)
        self._room(thread)
        names = self._agents(person, agents)
        mentions = " ".join(f"@{name}" for name in names if f"@{name}" not in content)
        return Reply(thread, _message_payload(person, f"{mentions} {content}".strip(), names, via))

    def check_thread(self, viewer, thread, limit):
        room = self._room(thread)
        hidden = {f"channel/{name}" for name in self.access.hidden_rooms(viewer)}
        request = Poll(thread, None, None, None, None, None, "desc", max(1, min(limit, 100)) * 2,
                       "workspace.message", None, "thinking,todos", hidden, dm_privacy_addresses(viewer))
        events = self.reads.read_room(request).rows
        messages = []
        last_human = last_agent_reply = last_agent_progress = 0
        for event in reversed(events):
            if event.type != "workspace.message.posted":
                continue
            payload = event.payload or {}
            kind = payload.get("message_type") or "chat"
            source = event.source or ""
            timestamp = int(event.timestamp or 0)
            if source.startswith("human:"):
                last_human = max(last_human, timestamp)
            elif kind == "chat":
                last_agent_reply = max(last_agent_reply, timestamp)
            else:
                last_agent_progress = max(last_agent_progress, timestamp)
            if kind in ("chat", "status"):
                content = payload.get("content") or ""
                messages.append(HubMessage(
                    event.id, payload.get("sender_name") or source.split(":", 1)[-1],
                    "agent" if source.startswith("openagents:") else "person" if source.startswith("human:") else "system",
                    kind, content[:MESSAGE_PREVIEW_CHARS] + ("?" if len(content) > MESSAGE_PREVIEW_CHARS else ""),
                    tuple(attachment.get("filename") for attachment in payload.get("attachments") or []
                          if isinstance(attachment, dict)),
                    timestamp,
                ))
        if last_agent_progress > last_agent_reply and self.clock() - last_agent_progress < WORKING_WINDOW_MS:
            state = "working"
        elif last_agent_reply and last_agent_reply >= last_human:
            state = "replied"
        else:
            state = "waiting"
        visible = tuple(message for message in messages if message.type == "chat" or message is messages[-1])
        return ThreadState(thread, room.title, state, visible[-limit:])

    def list_threads(self, person, limit):
        return self.facts.started_rooms(person, max(1, min(limit, 100)))
