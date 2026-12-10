"""Decide which reactions to store and which can wake a bot."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from typing import Protocol, TypedDict

from app.business.access import Principal
from app.business.bot_posts import NO_REPLY
from app.business.conversations import Message, UnitOfWork
from app.business.shared_facts import Access, Agents, Messages, Rooms


REPLY_IF_HELPFUL = "If a reply helps (a correction, the missing piece, a question back)"
REACTION_REPLY = f"{REPLY_IF_HELPFUL}, reply briefly in the thread. Otherwise answer with exactly {NO_REPLY} and nothing else."


class ReactionChange(Enum):
    KEEP = auto()
    ADD = auto()
    REMOVE = auto()


def plan_reaction(active: bool, exists: bool) -> ReactionChange:
    if active == exists:
        return ReactionChange.KEEP
    return ReactionChange.ADD if active else ReactionChange.REMOVE


def wakes_reaction_author(source: str) -> bool:
    """A new reaction can wake only a bot author."""
    return source.startswith("openagents:")


def is_reactable(workspace_id: str, network_id: str, event_type: str, source: str, payload: dict | None) -> bool:
    return (
        network_id == workspace_id and event_type == "workspace.message.posted"
        and source.startswith(("human:", "openagents:"))
        and (payload or {}).get("message_type", "chat") == "chat"
    )


@dataclass(frozen=True)
class ReactionKey:
    message_id: str
    email: str
    emoji: str


@dataclass(frozen=True)
class ReactedBy:
    message_id: str
    emoji: str
    email: str


class ReactionSummary(TypedDict):
    emoji: str
    count: int
    mine: bool
    people: list[str]


class LoadedReaction(Protocol):
    # [DRIVEN-PORT]: LoadedReaction.remove()
    def remove(self) -> None:
        """Concept: one person's stored reaction on a message.
        Contract: stages the reaction's deletion. The caller owns commit.
        """


class ReactionRecords(Protocol):
    # [DRIVEN-PORT]: ReactionRecords.existing(key)
    def existing(self, key: ReactionKey) -> LoadedReaction | None:
        """Concept: the stored reactions on messages.
        Contract: returns the reaction of the message, person and emoji, or None. No lock.
        """

    # [DRIVEN-PORT]: ReactionRecords.add(key)
    def add(self, key: ReactionKey) -> None:
        """Concept: the stored reactions on messages.
        Contract: stages a new reaction of the message, person and emoji. The caller owns commit.
        """

    # [DRIVEN-PORT]: ReactionRecords.people(message_ids)
    def people(self, message_ids: Sequence[str]) -> Sequence[ReactedBy]:
        """Concept: the stored reactions on messages.
        Contract: returns the reactions on the messages in creation order, then by person email. No lock.
        """


class ReactionWorker(Protocol):
    # [DRIVEN-PORT]: ReactionWorker.schedule(workspace_id, key)
    def schedule(self, workspace_id: str, key: ReactionKey) -> None:
        """Concept: the wake a new reaction may give a bot, run after the reaction is saved.
        Contract: hands the reaction's wake to the caller's background scheduler; it runs later in its own
        session, and its failure is logged, not raised. The wake reads the message and the current hosted
        configuration, agent and sender again, and applies the current agent-use check.
        Not guaranteed: that the bot is woken.
        """


class ReactionPort(Protocol):
    # [DRIVING-PORT]: ReactionPort.set_reaction(workspace_id, viewer, role, message_id, emoji, active)
    def set_reaction(self, workspace_id: str, viewer: Principal, role: str | None,
                     message_id: str, emoji: str, active: bool) -> list[ReactionSummary]:
        """Use case: R3.2.
        Concept: a person's reaction on a chat message.
        Contract: in one unit of work, locks the message, adds or removes the person's reaction with the
        emoji as asked (a repeat changes nothing) and commits. After a new reaction commits, it reads the
        message again and, when it is still there and a bot's, schedules that bot's wake; a reaction removed
        or repeated wakes no one. Returns the message's reaction summaries. It refuses a caller who is not
        a signed-in member, admin or owner (403), and a message that is missing, not a chat message of a
        person or bot in this Workspace, or not visible to the person (404). Any error rolls back. Routers
        (app/routers/reactions.py) call it.
        Not guaranteed: that the bot is woken.
        """

    # [DRIVING-PORT]: ReactionPort.summaries(message_ids, email)
    def summaries(self, message_ids: Sequence[str], email: str) -> dict[str, list[ReactionSummary]]:
        """Use case: R4.1.
        Concept: the reactions shown on messages.
        Contract: returns, for each message, its reactions grouped by emoji in emoji order, each with its
        count, the people in creation order, and whether the person with the email is one of them. It
        opens no unit of work and checks no access. Routers (app/routers/reactions.py) call it.
        """


class ReactionRefused(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Reactions:
    def __init__(self, work: UnitOfWork, records: ReactionRecords, messages: Messages, rooms: Rooms,
                 access: Access, worker: ReactionWorker):
        self.work = work
        self.records = records
        self.messages = messages
        self.rooms = rooms
        self.access = access
        self.worker = worker

    def set_reaction(self, workspace_id, viewer, role, message_id, emoji, active):
        if not viewer.is_human or not viewer.email or role not in ("member", "admin", "owner"):
            raise ReactionRefused(403, "Sign in as a workspace member to react")
        self.work.open()
        try:
            message = self.messages.get(message_id, lock=True)
            if message is None:
                raise ReactionRefused(404, "Message not found")
            if (not is_reactable(workspace_id, message.network_id, message.type, message.source, message.payload)
                    or not self._visible(message, viewer)):
                raise ReactionRefused(404, "Message not found")
            key = ReactionKey(message_id, viewer.email, emoji)
            existing = self.records.existing(key)
            change = plan_reaction(active, existing is not None)
            if change is ReactionChange.ADD:
                self.records.add(key)
            elif change is ReactionChange.REMOVE and existing is not None:
                existing.remove()
            # An idempotent toggle still commits the caller's identity work and releases the lock.
            self.work.write()
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
        if change is ReactionChange.ADD:
            posted = self.messages.get(message_id)
            if posted is not None and wakes_reaction_author(posted.source):
                self.worker.schedule(workspace_id, key)
        return self.summaries((message_id,), viewer.email)[message_id]

    def _visible(self, message: Message, viewer: Principal) -> bool:
        if message.target.startswith("channel/"):
            room = self.rooms.room(message.target.removeprefix("channel/"))
            return room is not None and room.status not in (None, "deleted") and self.access.can_view_room(viewer, room)
        return f"human:{viewer.email}" in (message.source, message.target)

    def summaries(self, message_ids, email):
        grouped: dict[tuple[str, str], ReactionSummary] = {}
        for entry in self.records.people(message_ids):
            item = grouped.setdefault((entry.message_id, entry.emoji),
                                      {"emoji": entry.emoji, "count": 0, "mine": False, "people": []})
            item["count"] += 1
            item["mine"] |= entry.email == email
            item["people"].append(entry.email)
        result = {message_id: [] for message_id in message_ids}
        for (message_id, _), item in sorted(grouped.items()):
            result[message_id].append(item)
        return result


class ReactionWakeFacts(Protocol):
    # [DRIVEN-PORT]: ReactionWakeFacts.availability(workspace_id, agent)
    def availability(self, workspace_id: str, agent: str) -> bool:
        """Concept: an active hosted configuration and the reactor's identity.
        Contract: answers whether this server has an active configuration for the agent in the Workspace.
        No lock.
        Not guaranteed: whether the agent exists or the reactor may use it.
        """

    # [DRIVEN-PORT]: ReactionWakeFacts.sender(workspace_id, source)
    def sender(self, workspace_id: str, source: str) -> Principal | None:
        """Concept: an active hosted configuration and the reactor's identity.
        Contract: resolves the source as a message sender; a person keeps a human principal even without a
        Workspace role. None when it cannot be resolved. No lock.
        """


class ReactionWakeEffects(Protocol):
    # [DRIVEN-PORT]: ReactionWakeEffects.claim(key)
    def claim(self, key: ReactionKey) -> bool:
        """Concept: the once-a-minute wake of a bot by one person's emoji on one message.
        Contract: answers yes for the first claim of the message, person and emoji in a minute, and no for
        a repeat; it answers yes when the cache is missing or fails.
        Not guaranteed: at most one wake a minute when the cache is unavailable.
        """

    # [DRIVEN-PORT]: ReactionWakeEffects.invoke(workspace_id, agent, key, trigger)
    def invoke(self, workspace_id: str, agent: str, key: ReactionKey, trigger: Message) -> None:
        """Concept: the hosted run a reaction starts.
        Contract: submits a hosted run of the agent with the trigger message, and returns at once. A run
        that fails posts no error in the room.
        Not guaranteed: that the run finishes or answers.
        """


class ReactionWake:
    def __init__(self, facts: ReactionWakeFacts, effects: ReactionWakeEffects, speaker_label: Callable[[str], str],
                 make_id: Callable[[], str], now: Callable[[], int], messages: Messages, agents: Agents, access: Access):
        self.facts = facts
        self.messages = messages
        self.agents = agents
        self.access = access
        self.effects = effects
        self.speaker_label = speaker_label
        self.make_id = make_id
        self.now = now

    def wake(self, workspace_id: str, key: ReactionKey) -> None:
        message = self.messages.get(key.message_id)
        if message is None or str(message.network_id) != str(workspace_id):
            return
        found = self.trigger_for(workspace_id, message, key)
        if found is not None and self.effects.claim(key):
            agent, trigger = found
            self.effects.invoke(workspace_id, agent, key, trigger)

    def trigger_for(self, workspace_id: str, message: Message, key: ReactionKey) -> tuple[str, Message] | None:
        source = message.source or ""
        if not wakes_reaction_author(source) or message.type != "workspace.message.posted":
            return None
        agent = source.removeprefix("openagents:")
        if not self.facts.availability(workspace_id, agent):
            return None
        member = self.agents.agent(agent)
        if member is None:
            return None
        person = f"human:{key.email}"
        viewer = self.facts.sender(workspace_id, person)
        if viewer is None or not self.access.can_use_agent(viewer, member):
            return None
        who = self.speaker_label(person)
        said = " ".join(((message.payload or {}).get("content") or "").split())
        quoted = said[:300] + ("\u2026" if len(said) > 300 else "")
        content = (
            f'{who} reacted {key.emoji} to your message in this thread: "{quoted}"\n'
            f"This is their feedback on that message, not a new request. {REACTION_REPLY}"
        )
        target = message.target if message.target.startswith("channel/") else person
        return agent, Message(
            self.make_id(), workspace_id, "workspace.message.posted", person, target, self.now(),
            {"content": content, "message_type": "chat"},
            {"acting_for": key.email, "target_agents": [agent],
             "reaction": {"message_id": message.id, "emoji": key.emoji, "by": key.email, "text": content}},
            None,
        )
