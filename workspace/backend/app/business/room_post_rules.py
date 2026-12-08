"""Prepare room routing and the changes it will stage with the post."""

from dataclasses import dataclass, replace
from typing import Protocol

from app.business.conversations import Message
from app.business.direct_messages import NO_RESPONSE, PRIVATE_METADATA
from app.business.room_messages import PreparedRoomPost, RoomAddress, RoomChanges, RoomNotice, RoomPostMessage
from app.business.room_routing import (
    TASK_CHANNEL_PREFIX,
    HumanMentionRule,
    director_rule,
    explicit_agent_targets,
    extract_mentions,
    fallback_targets,
    title_from_message,
)


class InvalidMessageTarget(ValueError):
    pass


def require_message_target(target: str) -> None:
    for prefix in ("channel/", "human:", "openagents:"):
        if target.startswith(prefix) and target[len(prefix):].strip():
            return
    raise InvalidMessageTarget("target must be a room (channel/…), a person (human:…) or a bot (openagents:…)")


@dataclass(frozen=True)
class RoomAgent:
    agent_name: str
    display_name: str | None
    agent_type: str | None


@dataclass(frozen=True)
class PostingRoom:
    id: str
    name: str
    status: str | None
    title: str | None
    title_manually_set: bool
    visibility: str | None
    owner_email: str | None
    director_email: str | None
    master_agent: str | None
    response_mode: str | None
    orchestration_mode: str | None
    orchestration_instruction: str | None
    service_id: str | None
    participants: tuple[RoomAgent, ...]
    personal: bool


@dataclass(frozen=True)
class RoomPostingIdentity:
    email: str | None
    display_name: str
    guest: bool
    scope_checks_mentions: bool
    defer_routing: bool
    route_explicit_mentions: bool


@dataclass(frozen=True)
class ActiveRoomWorkflow:
    step_agent: str | None


class RoomRoutingFacts(Protocol):
    def session_revoked(self, message: Message) -> bool: ...

    def reply_requester(self, message: Message) -> str | None: ...

    def guest_agent(self, source: str) -> bool: ...

    def guest_person(self, source: str) -> bool: ...

    def failure_report(self, message: Message) -> bool: ...

    def identity(self, message: Message) -> RoomPostingIdentity: ...

    def room(self, message: Message) -> PostingRoom | None: ...

    def agents(self) -> tuple[RoomAgent, ...]: ...

    def check_private_room(self, message: Message, room: PostingRoom, email: str | None) -> None: ...

    def attach_reply(self, message: Message, room: PostingRoom | None) -> None: ...

    def service_target(self, message: Message, room: PostingRoom, email: str | None) -> str: ...

    def allowed_agents(self, message: Message, room: PostingRoom | None, email: str | None,
                       agents: tuple[RoomAgent, ...]) -> tuple[list[str], list[str]]: ...

    def blocked_notice(self, room: PostingRoom, agent: str) -> RoomNotice: ...

    def workflow(self, room: PostingRoom) -> ActiveRoomWorkflow | None: ...

    def online(self, room: PostingRoom) -> set[str]: ...

    def stopped(self, room: PostingRoom) -> bool: ...

    def review_handoff(self, message: Message, room: PostingRoom) -> list[str] | None: ...

    def completion_enabled(self) -> bool: ...

    def legacy_router_enabled(self) -> bool: ...

    def addresses_people(self, message: Message) -> bool: ...

    async def director_targets(self, message: Message, room: PostingRoom, candidates: list[str],
                               identity: RoomPostingIdentity) -> list[str]: ...

    async def conversation_targets(self, message: Message, room: PostingRoom, candidates: list[str],
                                   identity: RoomPostingIdentity,
                                   notices: list[RoomNotice], *,
                                   blocked_agents: tuple[str, ...],
                                   mention_rule: HumanMentionRule) -> list[str] | None: ...

    async def legacy_targets(self, message: Message, room: PostingRoom, identity: RoomPostingIdentity, *,
                             workflow: bool) -> list[str]: ...


class RoomPostRules:
    def __init__(self, facts: RoomRoutingFacts):
        self.facts = facts

    async def prepare(self, request: RoomPostMessage, *,
                      mention_rule: HumanMentionRule = HumanMentionRule.ANYWHERE) -> PreparedRoomPost:
        require_message_target(request.target)
        message = replace(request, payload=dict(request.payload or {}),
                          metadata={key: value for key, value in (request.metadata or {}).items()
                                    if key not in PRIVATE_METADATA})
        payload, metadata = message.payload, message.metadata
        source = message.source
        room_target = isinstance(message.target, RoomAddress)
        person = source.startswith("human:")
        agent = source.startswith("openagents:")
        content = payload.get("content", "")
        kind = payload.get("message_type", "chat")

        if agent and room_target and (kind or "chat") == "chat":
            requester = self.facts.reply_requester(message)
            metadata.pop("requester_email", None)
            if requester:
                metadata["requester_email"] = requester
        if agent and self.facts.session_revoked(message):
            metadata["session_error"] = "session_revoked"
            return PreparedRoomPost(message)
        if agent and self.facts.guest_agent(source):
            metadata["target_agents"] = [NO_RESPONSE]
            return PreparedRoomPost(message)
        if kind in ("thinking", "status", "todos", "approval", "artifact"):
            if person and not metadata.get("target_agents"):
                metadata["target_agents"] = [NO_RESPONSE]
            return PreparedRoomPost(message)
        if (metadata.get("share_hold") and self.facts.guest_person(source)) or (agent and self.facts.failure_report(message)):
            metadata["target_agents"] = [NO_RESPONSE]
            return PreparedRoomPost(message)

        members = self.facts.agents()
        known = [member.agent_name for member in members]
        protected = {member.agent_name for member in members if member.agent_type == "cloud:openagents"}
        identity = self.facts.identity(message)
        room = self.facts.room(message) if room_target else None
        if person:
            if identity.display_name:
                payload["sender_display_name"] = identity.display_name
            if room and (room.personal or (room.visibility or "workspace") == "private") and not identity.guest:
                self.facts.check_private_room(message, room, identity.email)
            self.facts.attach_reply(message, room)

        changes = RoomChanges(unarchive=bool(room and room.status == "archived" and person))
        if changes.unarchive:
            metadata["thread_unarchived"] = True
            room = replace(room, status="active")
        if room and room.service_id and person:
            metadata["target_agents"] = [self.facts.service_target(message, room, identity.email)]
            return PreparedRoomPost(message, changes, check_archive=True)

        notices = []
        blocked_agents: tuple[str, ...] = ()
        if person and identity.scope_checks_mentions:
            known, denied = self.facts.allowed_agents(message, room, identity.email, members)
            blocked_agents = tuple(denied)
            if room:
                metadata["blocked_agents"] = denied
                notices.extend(self.facts.blocked_notice(room, member.agent_name)
                               for member in members if member.agent_name in denied)
        mentions = extract_mentions(content, known)
        if person and room and not identity.guest:
            title = title_from_message(room, content)
            changes = replace(changes, title=title, posting_person=identity.email)
            if title is not None:
                room = replace(room, title=title)

        def planned(targets=None, *, joins=(), drop_sentinel=False, complete=False, task=False):
            if targets is not None or (person and not metadata.get("target_agents")):
                metadata["target_agents"] = targets or [NO_RESPONSE]
            return PreparedRoomPost(message, replace(changes, notices=tuple(notices),
                                        agents_to_join=tuple(joins), drop_no_response_member=drop_sentinel),
                                    route_completion=complete, classify_task=task,
                                    check_archive=bool(person and room), check_title=bool(person and room and not identity.guest))

        if not room:
            return planned()
        if room.personal:
            return planned(["yumi"] if source.startswith(("human:", "system:watch")) else [])
        if (workflow := self.facts.workflow(room)) is not None:
            step_agent = workflow.step_agent
            if step_agent and source.startswith(("system:", "human:")):
                targets = await self.facts.conversation_targets(
                    message, room, [step_agent], replace(identity, defer_routing=False), notices,
                    blocked_agents=blocked_agents, mention_rule=HumanMentionRule.LEADING_FIRST,
                ) if person else None
                return planned([step_agent] if targets is None else targets, joins=(step_agent,))
            return planned([])
        if not person and not agent:
            return planned()

        online = self.facts.online(room)
        explicit = explicit_agent_targets(message, content, known, protected)
        if protected.intersection(mentions):
            mentions = [name for name in mentions if name not in protected]
            if person and not room.name.startswith("routines:"):
                names = ", ".join(sorted(protected))
                notices.append(RoomNotice(
                    f"ℹ️ {names} is a personal assistant and cannot join team threads. "
                    f"Open a direct conversation with {names} from the sidebar.",
                    "builtin_not_in_thread",
                ))

        candidates = [name for name in known if name not in protected]
        verdict = director_rule(message, room, mentions, identity.email)
        director_targets = None
        if verdict == "informational":
            director_targets = await self.facts.director_targets(message, room, candidates, identity)
            if not director_targets:
                for key in ("routing_choice", "routing_decision", "router_unavailable"):
                    metadata.pop(key, None)
                metadata["informational"] = True
                metadata["director_email"] = room.director_email
                return planned([])
            verdict = "non_director"
        if verdict == "non_director":
            metadata["from_non_director"] = True
            metadata["director_email"] = room.director_email
        conversation = director_targets if director_targets is not None else await self.facts.conversation_targets(
            message, room, candidates, identity, notices, blocked_agents=blocked_agents, mention_rule=mention_rule,
        )
        participants = [p for p in room.participants if p.agent_name not in protected | {NO_RESPONSE}]
        complete = False
        if agent and self.facts.stopped(room):
            targets = []
        elif identity.route_explicit_mentions and explicit is not None:
            targets = explicit
        elif (agent and self.facts.completion_enabled() and len(participants) >= 2
              and (room.orchestration_mode or "dynamic") == "dynamic" and not room.service_id
              and not room.name.startswith(("task:", "routine:", "routines:", "dm:", "issue-work-"))):
            targets = []
            complete = bool(kind == "chat" and metadata.get("status_kind") == "completed"
                            and metadata.get("in_reply_to") and room.response_mode != "passive")
        elif conversation is not None:
            targets = conversation
        elif person and not mentions and self.facts.addresses_people(message):
            targets = []
        elif agent and explicit is None and (reviewers := self.facts.review_handoff(message, room)) is not None:
            targets = reviewers
        elif len(participants) >= 2:
            if person and mentions:
                targets = mentions
            elif self.facts.legacy_router_enabled() and ((room.orchestration_mode or "dynamic").lower() == "workflow"
                                                        or explicit is None):
                targets = await self.facts.legacy_targets(message, room, identity,
                    workflow=(room.orchestration_mode or "dynamic").lower() == "workflow")
            else:
                targets = explicit if explicit is not None else fallback_targets(message, room, mentions, online)
        else:
            targets = explicit if explicit is not None else fallback_targets(message, room, mentions, online)

        targets = [name for name in targets if name not in protected]
        may_join = bool((person or explicit is not None) and not room.name.startswith("routines:"))
        return planned(targets, joins=targets if may_join else (), drop_sentinel=may_join,
                       complete=complete, task=room.name.startswith(TASK_CHANNEL_PREFIX))
