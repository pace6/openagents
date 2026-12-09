"""Post room messages in one transaction after deciding how to route them."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from app.business.conversations import AppendedMessage, ApprovedTarget, Message, UnitOfWork
from app.business.direct_messages import SESSION_REVOKED
from app.business.message_delivery import check_delivery_fingerprint, delivery_fingerprint, delivery_id
from app.business.room_approval import RoomApproval, RoomApprovalFacts, plan_approval, request_targets
from app.business.room_routing import HumanMentionRule, title_from_message
from app.business.shared_facts import Messages, Rooms
from app.business.task_progress import TaskProgressState


logger = logging.getLogger(__name__)


class RoomMessageRejected(ValueError):
    pass


class RoomAddress(str):
    """The event address of a room."""


class WorkspaceAddress(str):
    """The original event address of a workspace broadcast."""


@dataclass(frozen=True)
class RoomPostMessage(Message):
    target: RoomAddress | WorkspaceAddress


@dataclass(frozen=True)
class RoomMessageReceipt:
    message: Message


@dataclass(frozen=True)
class AppendedRoomMessage(AppendedMessage):
    route_completion: bool
    classify_task: bool


RoomPostResult = AppendedRoomMessage | RoomMessageReceipt


@dataclass(frozen=True)
class RoomNotice:
    text: str
    kind: str


@dataclass(frozen=True)
class RoomChanges:
    unarchive: bool = False
    title: str | None = None
    posting_person: str | None = None
    agents_to_join: tuple[str, ...] = ()
    drop_no_response_member: bool = False
    notices: tuple[RoomNotice, ...] = ()


@dataclass(frozen=True)
class PreparedRoomPost:
    message: Message
    changes: RoomChanges = RoomChanges()
    route_completion: bool = False
    classify_task: bool = False
    check_archive: bool = False
    check_title: bool = False


@dataclass(frozen=True)
class RoutingAssignment:
    agents: tuple[str, ...]


@dataclass(frozen=True)
class RecordedNotice:
    """A decision line stored by the parent without addressing an agent."""


PreparedDestination = RoutingAssignment | ApprovedTarget | RecordedNotice


class RoomNoticeStore(Protocol):
    def stage_notice(self, room_name: str, notice: RoomNotice, *, trigger_id: str) -> None: ...


class RoomMessageStore(Messages, Protocol):
    def append(self, message: Message) -> AppendedMessage: ...

    def append_notice(self, notice: Message) -> AppendedMessage: ...


class RoomPostPreparation(Protocol):
    async def prepare(self, message: RoomPostMessage, *,
                      mention_rule: HumanMentionRule = HumanMentionRule.ANYWHERE) -> PreparedRoomPost: ...


class RoomPostContext(Protocol):
    def session_revoked(self, message: Message) -> bool: ...

    def allow_stale_session(self, message: Message) -> bool: ...

    def stage(self, message: Message, changes: RoomChanges) -> None: ...

    def task_state(self, message: Message) -> TaskProgressState | None: ...

    def resume_task(self, task: TaskProgressState) -> None: ...

    def approval_facts(self, message: Message, targets: list[str]) -> RoomApprovalFacts: ...

    async def stage_approval(self, message: Message, approval: RoomApproval, append: Callable[[Message], AppendedMessage],
                             after_commit: Callable[[Callable[[], None]], None]) -> None: ...

    def stamp_instructions(self, message: Message) -> None: ...


class RoomPostEffects(Protocol):
    def after_save(self, posted: AppendedMessage, plan: PreparedRoomPost) -> tuple[Callable[[], None], ...]: ...


class RoomFollowUps(Protocol):
    async def complete_room(self, answer: Message) -> None: ...

    async def classify_task_post(self, message: Message) -> None: ...


class RoomMessagePort(Protocol):
    async def post_message(self, message: RoomPostMessage, key: str | None = None) -> RoomPostResult: ...

    async def answer(self, item: str, reply: RoomPostMessage, key: str | None = None) -> RoomPostResult: ...


class RoomMessageStaging(Protocol):
    async def stage_message(self, message: RoomPostMessage, prepared: PreparedDestination | None = None, *,
                            mention_rule: HumanMentionRule = HumanMentionRule.ANYWHERE,
                            stage_parent: Callable[[], None] | None = None) -> AppendedMessage: ...


class RoomMessages:
    def __init__(self, work: UnitOfWork, messages: RoomMessageStore, preparation: RoomPostPreparation,
                 context: RoomPostContext, effects: RoomPostEffects, rooms: Rooms):
        self.work = work
        self.messages = messages
        self.preparation = preparation
        self.context = context
        self.effects = effects
        self.rooms = rooms

    async def post_message(self, message: RoomPostMessage, key: str | None = None) -> RoomPostResult:
        return await self._post(message, key)

    async def answer(self, item: str, reply: RoomPostMessage, key: str | None = None) -> RoomPostResult:
        reply = replace(reply, metadata={**(reply.metadata or {}), "in_reply_to": item})
        return await self._post(reply, key)

    async def stage_message(self, message: RoomPostMessage, prepared: PreparedDestination | None = None, *,
                            mention_rule: HumanMentionRule = HumanMentionRule.ANYWHERE,
                            stage_parent: Callable[[], None] | None = None) -> AppendedMessage:
        """Post within the calling operation's unit of work."""
        if isinstance(prepared, RecordedNotice):
            return self.messages.append_notice(message)
        if prepared is None:
            plan = await self.preparation.prepare(message, mention_rule=mention_rule)
        else:
            # These callers already assigned or approved a specific target.
            targets = list(prepared.agents) if isinstance(prepared, RoutingAssignment) else [prepared.agent]
            metadata = {**(message.metadata or {}), "target_agents": targets}
            metadata.pop("thread_agent_instructions", None)
            plan = PreparedRoomPost(replace(message, metadata=metadata))
        if stage_parent is not None:
            stage_parent()
        return await self._save(plan, approved=isinstance(prepared, ApprovedTarget))

    async def _post(self, request: RoomPostMessage, key: str | None) -> RoomPostResult:
        if key:
            if self.context.session_revoked(request):
                raise RoomMessageRejected(SESSION_REVOKED)
            message_id = delivery_id(request.network_id, request.source, key)
            fingerprint = delivery_fingerprint(request)
            saved = self.messages.get(message_id)
            if saved is not None:
                check_delivery_fingerprint(saved.metadata, fingerprint)
                return RoomMessageReceipt(saved)
            message = replace(request, id=message_id, metadata={
                **(request.metadata or {}), "_delivery_hash": fingerprint,
            })
        else:
            message = request

        plan = await self.preparation.prepare(message)
        self.work.open()
        try:
            if key:
                # Claim the original request, before room changes or the append.
                fingerprint = delivery_fingerprint(request)
                self.messages.claim_key(request.source, key)
                saved = self.messages.get(message.id)
                if saved is not None:
                    check_delivery_fingerprint(saved.metadata, fingerprint)
                    self.work.rollback()
                    return RoomMessageReceipt(saved)
            posted = await self._save(plan)
            self.work.commit()
            return posted
        except Exception:
            self.work.rollback()
            raise

    async def _save(self, plan: PreparedRoomPost, *, approved: bool = False) -> AppendedRoomMessage:
        message = plan.message
        self._stage_room(plan)
        if not approved and (targets := request_targets(message)):
            approval = plan_approval(message, targets, self.context.approval_facts(message, targets))
            await self.context.stage_approval(message, approval, self.messages.append, self.work.after_commit)
        self.context.stamp_instructions(message)
        posted = self.messages.append(message)
        if ((message.metadata or {}).get("session_error") == "session_revoked"
                and not self.context.allow_stale_session(message)):
            raise RoomMessageRejected(SESSION_REVOKED)
        for effect in self.effects.after_save(posted, plan):
            self.work.after_commit(effect)
        return AppendedRoomMessage(posted.message, posted.notices, plan.route_completion, plan.classify_task)

    def _stage_room(self, plan: PreparedRoomPost) -> None:
        message, changes = plan.message, plan.changes
        if plan.check_archive or plan.check_title:
            current = self.rooms.room(message.target.removeprefix("channel/"), lock=True)
            changes = replace(changes, unarchive=bool(current and plan.check_archive and current.status == "archived"),
                              title=title_from_message(current, message.payload.get("content", ""))
                              if current and plan.check_title else None)
            if changes.unarchive:
                message.metadata["thread_unarchived"] = True
            elif plan.changes.unarchive:
                message.metadata.pop("thread_unarchived", None)
        self.context.stage(message, changes)
        if plan.classify_task and message.source.startswith("human:"):
            try:
                task = self.context.task_state(message)
                if task and task.status == "need_input" and not task.approval_pending:
                    self.context.resume_task(task)
            except Exception:
                logger.exception("Kanban task progress hook failed for %s", message.id)
