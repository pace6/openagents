"""Finish routing a message that was saved before the model was asked."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from typing import Protocol

from app.business.conversations import AppendedMessage, AsyncEffect, Delivery, Message, UnitOfWork
from app.business.room_routing import routing_choice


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
class DeferredAssignment:
    type: str
    source: str
    target: str
    visibility: str
    payload: dict
    metadata: dict


def deferred_assignment(record: Message, room_id: str | None, targets: tuple[str, ...]) -> DeferredAssignment:
    return DeferredAssignment(
        record.type, record.source, record.target, record.visibility or "channel",
        {**deepcopy(record.payload or {}), "message_type": "chat"},
        {"routing_assignment": {
            "message_id": record.id, "agent": targets[0], "agents": list(targets), "thread_id": room_id,
            "automatic": True,
        }, "acting_for": record.source.removeprefix("human:").lower(), "target_agents": list(targets)},
    )


@dataclass(frozen=True)
class DeferredUpdate:
    message: Message
    assignment: AppendedMessage | None


class DeferredStore(Protocol):
    def pending(self, message_id: str) -> DeferredRouting | None: ...

    def end_read(self) -> None: ...

    async def save(self, request: DeferredRouting, decision: DeferredDecision | None,
                   make_assignment: Callable[[Message, str | None, tuple[str, ...]], DeferredAssignment],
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
            decision = None
            if should_route:
                result = await self.model.choose(request)
                targets = tuple(name for name in result.targets if name in request.candidates)
                metadata = dict(result.metadata)
                if not targets and metadata.get("routing_decision") != "stop":
                    routing_choice(replace(request.message, metadata=metadata), request.candidates)
                decision = DeferredDecision(targets, metadata)
        finally:
            self.store.end_read()
        self.work.open()
        try:
            update = await self.store.save(request, decision, deferred_assignment, self.work.after_commit)
            if update is not None:
                self.work.after_commit(self.store.publish_effect(update))
                if update.assignment is not None:
                    self.work.after_commit(AsyncEffect(partial(self.delivery.deliver, update.assignment.message)))
            self.work.commit()
            return update
        except Exception:
            self.work.rollback()
            raise
