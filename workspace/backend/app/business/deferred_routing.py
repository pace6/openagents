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
    # [DRIVEN-PORT]: DeferredStore.pending(message_id)
    def pending(self, message_id: str) -> DeferredRouting | None:
        """Concept: a posted message whose recipient choice was deferred.
        Contract: returns the message with its candidate agents and its room's id while the message carries
        the deferred marker; the room id is absent when the room is not active. It returns None when the
        message is missing or has no marker. No lock.
        """

    # [DRIVEN-PORT]: DeferredStore.end_read()
    def end_read(self) -> None:
        """Concept: a posted message whose recipient choice was deferred.
        Contract: rolls back the read's transaction before the operation opens its unit of work.
        """

    # [DRIVEN-PORT]: DeferredStore.save(request, decision, make_assignment, after_commit)
    async def save(self, request: DeferredRouting, decision: DeferredDecision | None,
                   make_assignment: Callable[[Message, str | None, tuple[str, ...]], DeferredAssignment],
                   after_commit: Callable[[Callable[[], None]], None]) -> DeferredUpdate | None:
        """Concept: a posted message whose recipient choice was deferred.
        Contract: locks the message and reads the marker again: when the marker is gone it releases its
        read locks and returns None. Otherwise it removes the marker in the unit of work; with no decision,
        or for a recalled message, it saves only that and returns None. With a decision it saves the
        decision's routing fields on the message and, when agents were chosen, stages the assignment
        message that `make_assignment` builds; a held request stages its card, approval and notification
        in the same unit of work. It returns the saved message and the assignment, if any.
        Not guaranteed: that a chosen agent gets an assignment: when the event credential is refused or the
        request gate rejects it, the decision is saved without one and the refusal is logged.
        """

    # [DRIVEN-PORT]: DeferredStore.publish_effect(update)
    def publish_effect(self, update: DeferredUpdate) -> Callable[[], None]:
        """Concept: a posted message whose recipient choice was deferred.
        Contract: returns the effect that publishes the saved message, and the assignment if any, to live
        subscribers. The operation registers it to run after the commit.
        Not guaranteed: that a subscriber receives it.
        """


class DeferredModel(Protocol):
    # [DRIVEN-PORT]: DeferredModel.choose(request)
    async def choose(self, request: DeferredRouting) -> DeferredDecision:
        """Concept: the model's choice of recipients for a deferred message.
        Contract: asks the routing model for recipients among the request's candidates, with a human stop
        allowed, on the read's session, and returns the chosen names with the routing metadata the call
        set.
        Not guaranteed: that every chosen name is a candidate; the operation keeps only the candidates.
        """


class DeferredRoutingPort(Protocol):
    # [DRIVING-PORT]: DeferredRoutingPort.route_deferred(message_id)
    async def route_deferred(self, message_id: str) -> DeferredUpdate | None:
        """Use case: R5.1.
        Concept: choosing the recipients of a message that was saved before the model was asked.
        Contract: reads the pending message and, for a message in an active room with candidates that is
        not recalled, asks the model, outside the unit of work; it ends that read, then in one unit of work
        saves the decision with its assignment message and commits. After the commit it publishes the
        saved message and delivers the assignment to its agents. It keeps only chosen names that are
        candidates, and records a routing choice for the person when none is left and the model did not
        stop. It returns the update, or None when the message is no longer pending or nothing was decided.
        Not guaranteed: an assignment for a chosen agent; publication and delivery after the commit.
        """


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
