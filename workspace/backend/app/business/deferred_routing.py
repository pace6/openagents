"""Finish routing a message that was saved before the model was asked."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Protocol

from app.business.conversations import AppendedMessage, AsyncEffect, Delivery, Message, UnitOfWork


@dataclass(frozen=True)
class DeferredRouting:
    message: Message
    candidates: tuple[str, ...]
    room_id: str | None


@dataclass(frozen=True)
class DeferredDecision:
    targets: tuple[str, ...]
    metadata: dict


@dataclass(frozen=True)
class DeferredUpdate:
    message: Message
    assignment: AppendedMessage | None


class DeferredStore(Protocol):
    def pending(self, message_id: str) -> DeferredRouting | None: ...

    def end_read(self) -> None: ...

    async def save(self, request: DeferredRouting, decision: DeferredDecision | None,
                   after_commit: Callable[[Callable[[], None]], None]) -> DeferredUpdate | None: ...

    def publish_effect(self, update: DeferredUpdate) -> Callable[[], None]: ...


class DeferredModel(Protocol):
    async def choose(self, request: DeferredRouting) -> DeferredDecision: ...


class DeferredRoutingPort(Protocol):
    async def route_deferred(self, message_id: str) -> DeferredUpdate | None: ...


class RouteDeferred:
    def __init__(self, work: UnitOfWork, store: DeferredStore, model: DeferredModel, delivery: Delivery):
        self.work = work
        self.store = store
        self.model = model
        self.delivery = delivery

    async def route_deferred(self, message_id: str) -> DeferredUpdate | None:
        try:
            request = self.store.pending(message_id)
            if request is None:
                return None
            should_route = request.room_id and request.candidates and not request.message.metadata.get("recalled")
            decision = await self.model.choose(request) if should_route else None
        finally:
            self.store.end_read()
        self.work.open()
        try:
            update = await self.store.save(request, decision, self.work.after_commit)
            if update is not None:
                self.work.after_commit(self.store.publish_effect(update))
                if update.assignment is not None:
                    self.work.after_commit(AsyncEffect(partial(self.delivery.deliver, update.assignment.message)))
            self.work.commit()
            return update
        except Exception:
            self.work.rollback()
            raise
