"""Post room messages in one transaction after deciding how to route them."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from app.business.conversations import AppendedMessage, Message, UnitOfWork
from app.business.direct_messages import SESSION_REVOKED


class RoomMessageRejected(ValueError):
    pass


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


class RoomMessageStore(Protocol):
    def receipt(self, message: Message, key: str, *, claim: bool) -> tuple[Message, Message | None]: ...

    def append(self, message: Message) -> AppendedMessage: ...


class RoomPostPreparation(Protocol):
    async def prepare(self, message: Message) -> PreparedRoomPost: ...


class RoomPostContext(Protocol):
    def session_revoked(self, message: Message) -> bool: ...

    def allow_stale_session(self, message: Message) -> bool: ...

    async def stage(self, post: PreparedRoomPost, append: Callable[[Message], AppendedMessage],
                    after_commit: Callable[[Callable[[], None]], None]) -> Message: ...


class RoomPostEffects(Protocol):
    def after_save(self, posted: AppendedMessage, plan: PreparedRoomPost) -> tuple[Callable[[], None], ...]: ...


class RoomMessagePort(Protocol):
    async def post_message(self, message: Message, key: str | None = None) -> RoomPostResult: ...

    async def answer(self, item: str, reply: Message, key: str | None = None) -> RoomPostResult: ...


class RoomMessages:
    def __init__(self, work: UnitOfWork, messages: RoomMessageStore, preparation: RoomPostPreparation,
                 context: RoomPostContext, effects: RoomPostEffects):
        self.work = work
        self.messages = messages
        self.preparation = preparation
        self.context = context
        self.effects = effects

    async def post_message(self, message: Message, key: str | None = None) -> RoomPostResult:
        return await self._post(message, key)

    async def answer(self, item: str, reply: Message, key: str | None = None) -> RoomPostResult:
        reply = replace(reply, metadata={**(reply.metadata or {}), "in_reply_to": item})
        return await self._post(reply, key)

    async def _post(self, request: Message, key: str | None) -> RoomPostResult:
        if key:
            if self.context.session_revoked(request):
                raise RoomMessageRejected(SESSION_REVOKED)
            message, saved = self.messages.receipt(request, key, claim=False)
            if saved is not None:
                return RoomMessageReceipt(saved)
        else:
            message = request

        plan = await self.preparation.prepare(message)
        self.work.open()
        try:
            if key:
                # Claim the original request, before room changes or the append.
                _, saved = self.messages.receipt(request, key, claim=True)
                if saved is not None:
                    self.work.rollback()
                    return RoomMessageReceipt(saved)
            message = await self.context.stage(plan, self.messages.append, self.work.after_commit)
            posted = self.messages.append(message)
            if ((message.metadata or {}).get("session_error") == "session_revoked"
                    and not self.context.allow_stale_session(message)):
                raise RoomMessageRejected(SESSION_REVOKED)
            for effect in self.effects.after_save(posted, plan):
                self.work.after_commit(effect)
            self.work.commit()
            return AppendedRoomMessage(posted.message, posted.notices, plan.route_completion, plan.classify_task)
        except Exception:
            self.work.rollback()
            raise
