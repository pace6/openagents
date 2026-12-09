"""Prepare room routing and the changes it will stage with the post."""

from dataclasses import dataclass, replace
from typing import Protocol

from app.business.conversations import Message
from app.business.direct_messages import NO_RESPONSE, PRIVATE_METADATA
from app.business.room_recipient_selection import RoomRecipientSelection, RoutingPerson
from app.business.sharing import SharingMode
from app.business.room_messages import PreparedRoomPost, RoomAddress, RoomChanges, RoomNotice, RoomPostMessage
from app.business.room_routing import (
    TASK_CHANNEL_PREFIX,
    HumanMentionRule,
    addresses_people_only,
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

    def hidden_agents(self, email: str | None) -> set[str]: ...

    def request_modes(self, room: PostingRoom, email: str | None) -> dict[str, SharingMode]: ...

    def blocked_notice(self, room: PostingRoom, agent: str) -> RoomNotice: ...

    def workflow(self, room: PostingRoom) -> ActiveRoomWorkflow | None: ...

    def stopped(self, room: PostingRoom) -> bool: ...

    def review_handoff(self, message: Message, room: PostingRoom) -> list[str] | None: ...

    def completion_enabled(self) -> bool: ...



class RoomPostRules:
    def __init__(self, facts: RoomRoutingFacts, selection: RoomRecipientSelection):
        self.facts = facts
        self.selection = selection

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
            if room:
                modes = self.facts.request_modes(room, identity.email)
                addressed = extract_mentions(content, list({member.agent_name for member in room.participants}))
                denied = [name for name in addressed if modes.get(name) == "no"]
                known = [name for name in known if modes.get(name) in ("yes", "approval")]
                blocked_agents = tuple(denied)
                metadata["blocked_agents"] = denied
                notices.extend(self.facts.blocked_notice(room, member.agent_name)
                               for member in members if member.agent_name in denied)
            else:
                hidden = self.facts.hidden_agents(identity.email)
                known = [name for name in known if name not in hidden]
        mentions = extract_mentions(content, known)
        if person and room and not identity.guest:
            title = title_from_message(room, content)
            changes = replace(changes, title=title, posting_person=identity.email)
            if title is not None:
                room = replace(room, title=title)

        def planned(targets=None, *, joins=(), drop_sentinel=False, complete=False, task=False):
            if targets is not None:
                metadata["target_agents"] = targets or [NO_RESPONSE]
            return PreparedRoomPost(message, replace(changes, notices=tuple(notices),
                                        agents_to_join=tuple(joins), drop_no_response_member=drop_sentinel),
                                    route_completion=complete, classify_task=task,
                                    check_archive=bool(person and room), check_title=bool(person and room and not identity.guest))

        if not room:
            return planned()

        projected = (RoutingPerson(identity.email, payload.get("sender_display_name"))
                     if person and identity.email and not identity.guest else None)

        def blocked(name: str) -> None:
            notices.append(self.facts.blocked_notice(room, name))

        async def conversation(names, *, defer, rule):
            return await self.selection.conversation(message, room, names, defer=defer, guest=identity.guest,
                                                     projected=projected, blocked=blocked_agents,
                                                     on_blocked=blocked, mention_rule=rule)
        if room.personal:
            return planned(["yumi"] if source.startswith(("human:", "system:watch")) else [])
        if (workflow := self.facts.workflow(room)) is not None:
            step_agent = workflow.step_agent
            if step_agent and source.startswith(("system:", "human:")):
                targets = await conversation([step_agent], defer=False, rule=HumanMentionRule.LEADING_FIRST) if person else None
                return planned([step_agent] if targets is None else targets, joins=(step_agent,))
            return planned([])
        if not person and not agent:
            return planned()

        online = self.selection.online(room)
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
            director_targets = await self.selection.non_director(message, room, candidates, projected=projected)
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
        conversational = director_targets if director_targets is not None else await conversation(
            candidates, defer=identity.defer_routing, rule=mention_rule,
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
        elif conversational is not None:
            targets = conversational
        elif person and not mentions and addresses_people_only(message):
            targets = []
        elif (agent and explicit is None and self.selection.human_request_has_assignee(room)
              and (reviewers := self.facts.review_handoff(message, room)) is not None):
            targets = reviewers
        elif len(participants) >= 2:
            if person and mentions:
                targets = mentions
            elif self.selection.legacy_enabled() and ((room.orchestration_mode or "dynamic").lower() == "workflow"
                                                        or explicit is None):
                workflow = (room.orchestration_mode or "dynamic").lower() == "workflow"
                targets = await self.selection.route(
                    room, message, workflow_instruction=room.orchestration_instruction if workflow else None,
                    projected=projected,
                )
            else:
                targets = explicit if explicit is not None else fallback_targets(message, room, mentions, online)
        else:
            targets = explicit if explicit is not None else fallback_targets(message, room, mentions, online)

        targets = [name for name in targets if name not in protected]
        may_join = bool((person or explicit is not None) and not room.name.startswith("routines:"))
        return planned(targets, joins=targets if may_join else (), drop_sentinel=may_join,
                       complete=complete, task=room.name.startswith(TASK_CHANNEL_PREFIX))
