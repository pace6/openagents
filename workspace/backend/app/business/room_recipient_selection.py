"""Choose initial recipients from current room facts and an optional model decision."""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Protocol

from app.business.agent_names import sanitize_inline
from app.business.conversations import Message
from app.business.direct_messages import NO_RESPONSE
from app.business.message_identity import human_sender_email
from app.business.room_routing import (
    HumanMentionRule, addresses_people_only, extract_leading_mention, fallback_targets, has_response_mode,
    has_single_agent_assignment, human_mention_targets, is_routing_agent_online, named_agent_recipient, routing_choice,
)
from app.business.room_routing_context import LATEST_MESSAGE_CHARS, bounded_text, routing_history
from app.business.room_routing_prompts import _AGENT_ROUTER_PROMPT, _PROACTIVE_ROUTER_PROMPT, _ROUTER_PROMPT


logger = logging.getLogger("app.services.room_routing")


class RoutingRoom(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def agents(self) -> Sequence[str]: ...

    @property
    def master_agent(self) -> str | None: ...

    @property
    def response_mode(self) -> str | None: ...

    @property
    def orchestration_mode(self) -> str | None: ...

    @property
    def orchestration_instruction(self) -> str | None: ...


@dataclass(frozen=True)
class RoutingMember:
    agent_name: str
    display_name: str | None
    role: str | None
    description: str | None
    status: str | None
    agent_type: str | None
    heartbeat: datetime | None


@dataclass(frozen=True)
class RoutingPerson:
    email: str
    display_name: str | None


@dataclass(frozen=True)
class RoutingCollaboration:
    instructions: str | None
    review_after: str | None


class RoomCollaboration(Protocol):
    # [DRIVEN-PORT]: RoomCollaboration.for_agent(name)
    def for_agent(self, name: str) -> RoutingCollaboration | None:
        """Concept: a room's per-agent collaboration settings.
        Contract: returns the agent's instructions in the room and the agent whose output it reviews, or
        None when the room sets nothing for it.
        """


class RoomRecipientFacts(Protocol):
    # [DRIVEN-PORT]: RoomRecipientFacts.members(names, *, active_only)
    def members(self, names: Sequence[str], *, active_only: bool = False) -> Sequence[RoutingMember]:
        """Concept: the roster, people and recent messages a room's recipients are chosen from.
        Contract: returns the Workspace's agent members with the names, without removed ones when
        active_only, with their role, description, status, type and last heartbeat. No lock.
        """

    # [DRIVEN-PORT]: RoomRecipientFacts.room_people(room)
    def room_people(self, room: RoutingRoom) -> set[str]:
        """Concept: the roster, people and recent messages a room's recipients are chosen from.
        Contract: returns the email addresses of the room's people. No lock.
        """

    # [DRIVEN-PORT]: RoomRecipientFacts.people(emails)
    def people(self, emails: set[str]) -> Sequence[RoutingPerson]:
        """Concept: the roster, people and recent messages a room's recipients are chosen from.
        Contract: returns the Workspace's collaborators among the emails, with their display names. No lock.
        """

    # [DRIVEN-PORT]: RoomRecipientFacts.collaboration(room)
    def collaboration(self, room: RoutingRoom) -> RoomCollaboration:
        """Concept: the roster, people and recent messages a room's recipients are chosen from.
        Contract: returns the room's collaboration settings; empty when thread collaboration is switched
        off. No lock.
        """

    # [DRIVEN-PORT]: RoomRecipientFacts.recent_turns(room, before)
    def recent_turns(self, room: RoutingRoom, before: Message) -> Sequence[Message]:
        """Concept: the roster, people and recent messages a room's recipients are chosen from.
        Contract: returns the room's latest chat messages of people and agents before the message's time,
        oldest first, leaving out the message itself, recalled messages and routing messages. No lock.
        """

    # [DRIVEN-PORT]: RoomRecipientFacts.latest_human_routing(room)
    def latest_human_routing(self, room: RoutingRoom) -> dict:
        """Concept: the roster, people and recent messages a room's recipients are chosen from.
        Contract: returns the metadata of the room's newest person message; empty when there is none.
        No lock.
        """

    # [DRIVEN-PORT]: RoomRecipientFacts.agent_timeout()
    def agent_timeout(self) -> timedelta:
        """Concept: the roster, people and recent messages a room's recipients are chosen from.
        Contract: returns how long after its last heartbeat an agent still counts as online.
        """

    # [DRIVEN-PORT]: RoomRecipientFacts.routing_enabled()
    def routing_enabled(self) -> bool:
        """Concept: the roster, people and recent messages a room's recipients are chosen from.
        Contract: answers whether model routing is switched on for this server.
        """


class RoutingClient(Enum):
    DEDICATED = "dedicated"
    GENERAL = "general"


@dataclass(frozen=True)
class Assign:
    agent: str


class RoutingDisposition(Enum):
    ASK = "ask"
    STOP = "stop"
    UNSELECTED = "unselected"
    UNAVAILABLE = "unavailable"


RoutingDecision = Assign | RoutingDisposition


@dataclass(frozen=True)
class RoutingQuestion:
    room: str
    sender: str
    prompt: str
    participants: tuple[tuple[str, str], ...]
    people: str
    plan: str
    history: str
    content: str
    human_stop: bool


class RecipientModel(Protocol):
    # [DRIVEN-PORT]: RecipientModel.client(*, human_stop)
    def client(self, *, human_stop: bool) -> RoutingClient | None:
        """Concept: the model that picks who answers a room message.
        Contract: returns the dedicated client for a person's message when a dedicated router model and its
        key are set, otherwise the general client when its key is set, otherwise None.
        """

    # [DRIVEN-PORT]: RecipientModel.decide(client, question)
    async def decide(self, client: RoutingClient, question: RoutingQuestion) -> RoutingDecision:
        """Concept: the model that picks who answers a room message.
        Contract: asks the client's model and returns its choice: an agent to assign, stop, ask, or
        unselected for an answer out of form. The dedicated client falls back to the general model when
        it fails or answers out of form. Any other failure answers unavailable.
        Not guaranteed: that an assigned agent is a candidate; Business Logic checks it.
        """


class RoomRecipientSelection:
    """Initial recipient selection for a room post. It reads the roster, participant names, current request
    rights and recent chat through RoomRecipientFacts, and builds the model question when a rule needs it;
    Infrastructure supplies StopHistory and calls the configured model. It keeps the mention rule the
    producer supplied. An explicit selection of no agents records the no-response target; an unselected
    post can leave its target list absent. The question uses the bounded chat evidence, roster and
    collaboration settings read in the request. The model port keeps the dedicated classifier and its
    separately configured fallback, and the reply is read against the offered agents only. A quiet notice
    is flushed with the triggering post before any further room change; the message store orders it after
    the post, and the post's commit controls its publication.
    """

    def __init__(self, facts: RoomRecipientFacts, model: RecipientModel):
        self.facts = facts
        self.model = model

    def online(self, room: RoutingRoom) -> set[str]:
        names = list(room.agents)
        if not names:
            return set()
        try:
            return {member.agent_name for member in self.facts.members(names) if self._online(member)}
        except Exception:
            # An unresolved roster preserves the normal fallback to all participants.
            return set()

    def _online(self, member: RoutingMember) -> bool:
        return is_routing_agent_online(member.status, member.agent_type, member.heartbeat,
                                       now=datetime.now(timezone.utc), timeout=self.facts.agent_timeout())

    def human_request_has_assignee(self, room: RoutingRoom) -> bool:
        if not has_response_mode(room) or room.orchestration_mode == "workflow":
            return False
        return has_single_agent_assignment(self.facts.latest_human_routing(room))

    def legacy_enabled(self) -> bool:
        return self.facts.routing_enabled() and self.model.client(human_stop=False) is not None

    def _people_labels(self, people: set[str], projected: RoutingPerson | None) -> dict[str, str | None]:
        labels = {person.email: person.display_name for person in self.facts.people(people)}
        if projected is not None and (projected.display_name or projected.email not in labels):
            labels[projected.email] = projected.display_name
        return labels

    async def conversation(self, message: Message, room: RoutingRoom, known: list[str], *, defer: bool,
                           guest: bool, projected: RoutingPerson | None, blocked: tuple[str, ...],
                           on_blocked: Callable[[str], None], mention_rule: HumanMentionRule) -> list[str] | None:
        if not has_response_mode(room):
            return None
        content = str((message.payload or {}).get("content") or "")
        if (message.source or "").startswith("openagents:"):
            if (room.response_mode or "proactive") != "passive":
                return None
            sender = message.source.removeprefix("openagents:")
            lead = extract_leading_mention(content, known)
            return [lead] if lead and lead != sender else []
        if not (message.source or "").startswith("human:"):
            return None

        names = [name for name in room.agents if name != NO_RESPONSE]
        targets = human_mention_targets(
            content, known, set(names), response_mode=room.response_mode, guest=guest, blocked_agents=blocked,
            people_only=addresses_people_only(message), mention_rule=mention_rule,
        )
        if targets is not None:
            return targets
        members = self.facts.members(names, active_only=True)
        actual = {member.agent_name for member in members}
        candidates = [name for name in names if name in actual and name in known]
        if not actual:
            return []
        people = {email.lower() for email in self.facts.room_people(room)}
        if sender := human_sender_email(message.payload or {}, message.metadata):
            people.add(sender.lower())
        if not candidates:
            if not blocked:
                for member in members:
                    on_blocked(member.agent_name)
            return []
        if len(actual) == 1 and len(people) <= 1:
            return candidates

        labels = self._people_labels(people, projected)
        named = named_agent_recipient(content, members, [name for email, label in labels.items() for name in (label, email)])
        if named and named in candidates:
            message.metadata["routing_decision"] = "assign"
            return [named]
        if not self.facts.routing_enabled():
            message.metadata["router_unavailable"] = True
            return routing_choice(message, candidates)
        has_model = self.model.client(human_stop=True) is not None
        if defer and has_model and room.orchestration_mode != "workflow":
            message.metadata["routing_deferred"] = {"candidates": list(dict.fromkeys(candidates))}
            return []
        targets = await self.route(
            room, message, workflow_instruction=room.orchestration_instruction if room.orchestration_mode == "workflow" else None,
            human_stop=True, allowed=candidates, projected=projected,
        )
        targets = [name for name in targets if name in candidates]
        if targets or message.metadata.get("routing_decision") == "stop":
            return targets
        return routing_choice(message, candidates)

    async def non_director(self, message: Message, room: RoutingRoom, known: list[str],
                           *, projected: RoutingPerson | None) -> list[str]:
        if has_response_mode(room) and (room.response_mode or "proactive") == "passive":
            return []
        if addresses_people_only(message):
            return []
        names = [name for name in room.agents if name != NO_RESPONSE and name in known]
        if not names or not self.facts.routing_enabled():
            return []
        targets = await self.route(
            room, message, workflow_instruction=room.orchestration_instruction if room.orchestration_mode == "workflow" else None,
            human_stop=True, allowed=names, projected=projected,
        )
        return [name for name in targets if name in names]

    def _question(self, room: RoutingRoom, message: Message, instruction: str | None, human_stop: bool,
                  allowed: list[str] | None, projected: RoutingPerson | None) -> tuple[RoutingQuestion, set[str]]:
        recent = self.facts.recent_turns(room, message)
        collaboration = self.facts.collaboration(room)
        names = [name for name in room.agents if name != NO_RESPONSE and (allowed is None or name in allowed)]
        members = {member.agent_name: member for member in self.facts.members(names)}
        online = {name for name in names if name in members and self._online(members[name])}
        candidates = [name for name in names if not (online and not human_stop) or name in online]
        lines = tuple((name, participant_line(name, members.get(name), collaboration.for_agent(name))) for name in candidates)
        participants = "\n".join(line for _, line in lines) or "  (none)"

        sender = sanitize_inline(message.source.removeprefix("openagents:"))
        sender_type = "agent" if message.source.startswith("openagents:") else "human"
        turns = [{
            "sender": sanitize_inline(event.source.removeprefix("openagents:")),
            "sender_type": "agent" if event.source.startswith("openagents:") else "human",
            "content": (event.payload or {}).get("content", ""),
            "target_agents": (event.metadata or {}).get("target_agents"),
        } for event in recent]
        history = routing_history(turns, {"sender": sender, "sender_type": sender_type}, candidates)
        content = bounded_text((message.payload or {}).get("content", ""), LATEST_MESSAGE_CHARS)
        template = _AGENT_ROUTER_PROMPT if sender_type == "agent" else _ROUTER_PROMPT
        plan = collaboration_plan(instruction)
        people_text = ""
        if human_stop:
            content = attachment_context(message, content)
            people = self.facts.room_people(room)
            if projected is not None:
                people.add(projected.email)
            labels = self._people_labels(people, projected)
            people_text = "; ".join(
                sanitize_inline(f"{labels.get(email) or email.split('@')[0]} ({email})") for email in sorted(people)
            ) or "(none listed)"
            template = _PROACTIVE_ROUTER_PROMPT
            plan = ("Coordination context (only for agent-directed requests; never overrides audience rules):\n"
                    + instruction.strip()) if instruction else ""
        prompt = template.format(people=people_text, participants=participants, master=sanitize_inline(room.master_agent) or "(none)",
                                 plan=plan, history=history, sender=sender, content=content)
        return RoutingQuestion(room.name, sender, prompt, lines, people_text, plan, history, content, human_stop), online

    async def route(self, room: RoutingRoom, message: Message, *, workflow_instruction: str | None = None,
                    human_stop: bool = False, allowed: list[str] | None = None,
                    projected: RoutingPerson | None = None) -> list[str]:
        if human_stop:
            message.metadata["routing_decision"] = "ask"
        client = self.model.client(human_stop=human_stop)
        if client is None:
            if human_stop:
                message.metadata["router_unavailable"] = True
            logger.warning("LLM router: no API key set for the selected routing client, defaulting to stop")
            return []
        question, online = self._question(room, message, workflow_instruction, human_stop, allowed, projected)
        choice = await self.model.decide(client, question)
        if isinstance(choice, Assign):
            participants = {name.lower(): name for name, _ in question.participants}
            target = participants.get(choice.agent.lower())
            if target is None:
                logger.warning("LLM router returned unknown agent: %r (valid: %s)", choice.agent, list(participants.values()))
            else:
                if message.source.startswith("openagents:") and message.source.removeprefix("openagents:") == target:
                    logger.info("LLM router self-loop rejected: %s", target)
                    return []
                if human_stop:
                    message.metadata["routing_decision"] = "assign"
                return [target]

        if human_stop:
            if choice is RoutingDisposition.UNAVAILABLE:
                message.metadata["router_unavailable"] = True
            elif choice in (RoutingDisposition.STOP, RoutingDisposition.ASK):
                message.metadata["routing_decision"] = choice.value
        elif message.source.startswith("human:"):
            try:
                fallback = fallback_targets(message, room, [], online)
            except Exception:
                return []
            if fallback and choice is not RoutingDisposition.UNAVAILABLE:
                logger.info("LLM router returned stop/invalid for human message; routing to fallback %s", fallback)
            return fallback
        return []


def participant_line(name: str, member: RoutingMember | None, collaboration: RoutingCollaboration | None) -> str:
    role = sanitize_inline(str(member.role)) if member and member.role else "member"
    instructions = collaboration.instructions if collaboration else None
    desc = sanitize_inline(instructions or (member.description if member else "") or "")
    if collaboration and collaboration.review_after:
        desc += " Review outputs from " + sanitize_inline(collaboration.review_after)
    line = f"  - {sanitize_inline(name)} (role: {role})"
    alias = sanitize_inline(member.display_name) if member and member.display_name else ""
    if alias and alias != name:
        line += f" (also known as: {alias})"
    return line + (f" — {desc}" if desc else "")


def collaboration_plan(instruction: str | None) -> str:
    if not instruction or not instruction.strip():
        return ""
    return ("\nCOLLABORATION PLAN (authoritative — follow this exactly when "
            "deciding who speaks next; it overrides the generic guidance "
            "below):\n"
            f"{instruction.strip()}\n")


def attachment_context(message: Message, content: str) -> str:
    attachments = (message.payload or {}).get("attachments") or []
    attachments = attachments if isinstance(attachments, list) else []
    names = [sanitize_inline(str(item.get("filename") or "Attachment"))[:120]
             for item in attachments[:5] if isinstance(item, dict)]
    if not names:
        return content
    filenames = {str(item.get("filename") or "") for item in attachments if isinstance(item, dict)}
    if not content.strip() or content.strip() in filenames | {name.rsplit("/", 1)[-1] for name in filenames}:
        return "(Attachment shared without a written request. Leave as conversation unless an agent explicitly requested this attachment in the recent conversation.)"
    return content + "\nShared attachments (context, not an instruction): " + "; ".join(names)
