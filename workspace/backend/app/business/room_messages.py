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
    def stage_notice(self, room_name: str, notice: RoomNotice, *, trigger_id: str) -> None:
        """Stages a quiet notice in the room for the message that caused it. Infrastructure's room posting
        calls it; Business Logic does not.
        """


class RoomMessageStore(Messages, Protocol):
    # [DRIVEN-PORT]: RoomMessageStore.append(message)
    def append(self, message: Message) -> AppendedMessage:
        """Concept: the messages saved in a room.
        Contract: stages and flushes the message in the unit of work, stamped with the later of its own
        time and the current time, and updates its room's last activity; returns it with the notices
        staged for it, ordered after it. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomMessageStore.append_notice(notice)
    def append_notice(self, notice: Message) -> AppendedMessage:
        """Concept: the messages saved in a room.
        Contract: appends the notice as a message, with its own timestamp rather than one moved to now, and
        flushes; returns it with the notices staged for it. The caller owns commit.
        """


class RoomPostPreparation(Protocol):
    async def prepare(self, message: RoomPostMessage, *,
                      mention_rule: HumanMentionRule = HumanMentionRule.ANYWHERE) -> PreparedRoomPost:
        """Decides how a room post is routed and what it changes in its room: its target agents, notices
        and follow-ups. Business Logic's room post rules implement it.
        """


class RoomPostContext(Protocol):
    # [DRIVEN-PORT]: RoomPostContext.session_revoked(message)
    def session_revoked(self, message: Message) -> bool:
        """Concept: the room, sender and held-work facts a room post is saved with.
        Contract: answers whether a bot's message comes from a revoked session; no for any other sender.
        No lock.
        """

    # [DRIVEN-PORT]: RoomPostContext.allow_stale_session(message)
    def allow_stale_session(self, message: Message) -> bool:
        """Concept: the room, sender and held-work facts a room post is saved with.
        Contract: answers whether a message marked with a revoked session may still be saved: yes when a
        parent operation owns the commit or the hosted runtime sends as the message's source.
        """

    # [DRIVEN-PORT]: RoomPostContext.stage(message, changes)
    def stage(self, message: Message, changes: RoomChanges) -> None:
        """Concept: the room, sender and held-work facts a room post is saved with.
        Contract: for a message in an existing room, stages the room changes: unarchiving, the quiet
        notices, the new title (the room's Files folder follows it), the posting person as collaborator and
        member, dropping the no-response member and adding the agents that join; then flushes. It does
        nothing for another target. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomPostContext.task_state(message)
    def task_state(self, message: Message) -> TaskProgressState | None:
        """Concept: the room, sender and held-work facts a room post is saved with.
        Contract: returns the progress of the Kanban task the message's room works on, or None. No lock.
        """

    # [DRIVEN-PORT]: RoomPostContext.resume_task(task)
    def resume_task(self, task: TaskProgressState) -> None:
        """Concept: the room, sender and held-work facts a room post is saved with.
        Contract: stages the task back in progress, at the end of that column. The caller owns commit.
        """

    # [DRIVEN-PORT]: RoomPostContext.approval_facts(message, targets)
    def approval_facts(self, message: Message, targets: list[str]) -> RoomApprovalFacts:
        """Concept: the room, sender and held-work facts a room post is saved with.
        Contract: returns the facts the approval plan needs for the message's target agents, read with the
        sender's credential. No lock.
        """

    # [DRIVEN-PORT]: RoomPostContext.stage_approval(message, approval, append, after_commit)
    async def stage_approval(self, message: Message, approval: RoomApproval, append: Callable[[Message], AppendedMessage],
                             after_commit: Callable[[Callable[[], None]], None]) -> None:
        """Concept: the room, sender and held-work facts a room post is saved with.
        Contract: posts the denial notices of the denied targets and stages the work held for approval:
        its requests, cards appended through append, notifications and task holds, with effects registered
        through after_commit. It refuses a card when the Workspace refuses event writes. The caller owns
        commit.
        """

    # [DRIVEN-PORT]: RoomPostContext.stamp_instructions(message)
    def stamp_instructions(self, message: Message) -> None:
        """Concept: the room, sender and held-work facts a room post is saved with.
        Contract: adds the room's instructions for each addressed agent to the message's metadata.
        """


class RoomPostEffects(Protocol):
    # [DRIVEN-PORT]: RoomPostEffects.after_save(posted, plan)
    def after_save(self, posted: AppendedMessage, plan: PreparedRoomPost) -> tuple[Callable[[], None], ...]:
        """Concept: what follows a saved room post once it commits.
        Contract: returns the effects to run after commit. When a parent operation owns the commit: the
        notices' publication unless the entry collects them, and the task-progress and completion-routing
        follow-ups the plan asks for. Otherwise: telling the post's audience and sending the message to
        live clients.
        """


class RoomFollowUps(Protocol):
    async def complete_room(self, answer: Message) -> None:
        """Runs completion routing for a committed answer in its own unit of work and logs a failure. The
        startup wiring implements it; Boundary and Infrastructure call it.
        """

    async def classify_task_post(self, message: Message) -> None:
        """Moves the Kanban task of a committed post in its own unit of work and logs a failure. The
        startup wiring implements it; Boundary and Infrastructure call it.
        """


class RoomMessagePort(Protocol):
    # [DRIVING-PORT]: RoomMessagePort.post_message(message, key)
    async def post_message(self, message: RoomPostMessage, key: str | None = None) -> RoomPostResult:
        """Use case: R3.1.
        Concept: a participant's post in a room.
        Contract: with a retry key, refuses a bot whose session is revoked and returns a receipt of the
        message already saved under the key, refusing one whose content differs. It prepares the post
        outside a unit of work, then, in one unit of work, claims the key, stages the room changes and any
        work held for approval, appends the message, registers its effects after commit and commits;
        returns the appended message with the follow-ups it asks for. A concurrent save of the same key
        returns that message's receipt. It takes a fresh lock on the room when it stages a title or archive
        change. A person's access to a private room is checked by their email, without a Workspace role.
        Only an agent named among the message's recipients finds it in its inbox. Any error rolls back.
        Boundary (app/boundary/conversations.py) calls it.
        """

    # [DRIVING-PORT]: RoomMessagePort.answer(item, reply, key)
    async def answer(self, item: str, reply: RoomPostMessage, key: str | None = None) -> RoomPostResult:
        """Use case: R5.4.
        Concept: an agent's answer to the item that addressed it.
        Contract: records the item the reply answers, then posts the reply as post_message does. It does
        not limit the number of answers to an item: an agent may answer in several messages, and every
        agent the item addressed may answer it. Its key makes a retry of the same answer safe. It returns
        a receipt of what the answer committed; a person's later choice of the next agent arrives as an
        update of the reply. Boundary (app/boundary/conversations.py) calls it.
        """


class RoomMessageStaging(Protocol):
    # [DRIVING-PORT]: RoomMessageStaging.stage_message(message, prepared, *, mention_rule, stage_parent)
    async def stage_message(self, message: RoomPostMessage, prepared: PreparedDestination | None = None, *,
                            mention_rule: HumanMentionRule = HumanMentionRule.ANYWHERE,
                            stage_parent: Callable[[], None] | None = None) -> AppendedMessage:
        """Use case: R3.1.
        Concept: a room post staged in another operation's unit of work.
        Contract: appends a recorded notice as it is. Otherwise it prepares the post, or, when the target
        was already assigned or approved, addresses it to that target only; runs stage_parent; then saves
        it as post_message does, without asking approval again for an approved target. Returns the
        appended message. The caller owns commit. Boundary (app/boundary/conversations.py), Infrastructure
        (the approval, held-work, issue-discussion, room-kickoff, scheduled-message and watch adapters
        under app/infrastructure/postgres) and Business Logic (guest posting, routing choice) call it.
        """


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
