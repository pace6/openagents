"""Choose initial recipients from current room facts and an optional model decision."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Protocol, Sequence

from app.business.conversations import Message
from app.business.direct_messages import NO_RESPONSE
from app.business.message_identity import human_sender_email
from app.business.room_routing import (
    HumanMentionRule, addresses_people_only, extract_leading_mention, fallback_targets, has_response_mode,
    has_single_agent_assignment, human_mention_targets, is_routing_agent_online, named_agent_recipient, routing_choice,
)
from app.business.room_routing_context import LATEST_MESSAGE_CHARS, bounded_text, routing_history
from app.business.room_routing_prompts import _AGENT_ROUTER_PROMPT, _PROACTIVE_ROUTER_PROMPT, _ROUTER_PROMPT
from app.naming import sanitize_inline


logger = logging.getLogger("app.services.room_routing")


class Participant(Protocol):
    @property
    def agent_name(self) -> str: ...


class RoutingRoom(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def participants(self) -> Sequence[Participant]: ...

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
    def for_agent(self, name: str) -> RoutingCollaboration | None: ...


class RoomRecipientFacts(Protocol):
    def members(self, names: Sequence[str], *, active_only: bool = False) -> Sequence[RoutingMember]: ...

    def room_people(self, room: RoutingRoom) -> set[str]: ...

    def people(self, emails: set[str]) -> Sequence[RoutingPerson]: ...

    def collaboration(self, room: RoutingRoom) -> RoomCollaboration: ...

    def recent_turns(self, room: RoutingRoom, before: Message) -> Sequence[Message]: ...

    def latest_human_routing(self, room: RoutingRoom) -> dict: ...

    def agent_timeout(self) -> timedelta: ...

    def routing_enabled(self) -> bool: ...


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
    def client(self, *, human_stop: bool) -> RoutingClient | None: ...

    async def decide(self, client: RoutingClient, question: RoutingQuestion) -> RoutingDecision: ...


class RoomRecipientSelection:
    def __init__(self, facts: RoomRecipientFacts, model: RecipientModel):
        self.facts = facts
        self.model = model

    def online(self, room: RoutingRoom) -> set[str]:
        names = [person.agent_name for person in room.participants]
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
                           on_blocked, mention_rule: HumanMentionRule) -> list[str] | None:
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

        names = [person.agent_name for person in room.participants if person.agent_name != NO_RESPONSE]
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
        names = [person.agent_name for person in room.participants
                 if person.agent_name != NO_RESPONSE and person.agent_name in known]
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
        names = [p.agent_name for p in room.participants
                 if p.agent_name != NO_RESPONSE and (allowed is None or p.agent_name in allowed)]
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
            if choice is RoutingDisposition.UNAVAILABLE:
                try:
                    return fallback_targets(message, room, [], online)
                except Exception:
                    return []
            fallback = fallback_targets(message, room, [], online)
            if fallback:
                logger.info("LLM router returned stop/invalid for human message ? routing to fallback %s instead", fallback)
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
    return line + (f" ? {desc}" if desc else "")


def collaboration_plan(instruction: str | None) -> str:
    if not instruction or not instruction.strip():
        return ""
    return ("\nCOLLABORATION PLAN (authoritative ? follow this exactly when "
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
