"""Decide and record the next assignment after an answer has committed."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Protocol

from app.business.conversations import AsyncEffect, Delivery, Message, UnitOfWork
from app.business.rooms import Room, RoomAgent


@dataclass(frozen=True)
class CompletionQuestion:
    root_id: str
    step: int
    consumed: tuple[str, ...]
    candidates: tuple[str, ...]
    prompt: dict


@dataclass(frozen=True)
class CompletionDecision:
    question: CompletionQuestion
    result: dict


@dataclass(frozen=True)
class ReprepareCompletion:
    pass


@dataclass(frozen=True)
class CompletionUpdate:
    reply: Message
    assignment: Message | None = None


class CompletionStore(Protocol):
    async def question(self, answer: Message) -> CompletionQuestion | None: ...

    async def apply(self, answer: Message, decision: CompletionDecision | None) -> CompletionUpdate | ReprepareCompletion | None: ...

    def publish_effect(self, update: CompletionUpdate) -> Callable[[], None]: ...


class CompletionAccess(Protocol):
    def __call__(self, room: Room, agent: RoomAgent, requester: str) -> str: ...


class CompletionModel(Protocol):
    async def decide(self, context: dict) -> dict: ...


class RoomCompletionPort(Protocol):
    async def route_completion(self, answer: Message) -> CompletionUpdate | None: ...


class RoomCompletion:
    def __init__(self, work: UnitOfWork, store: CompletionStore, model: CompletionModel, delivery: Delivery):
        self.work = work
        self.store = store
        self.model = model
        self.delivery = delivery

    async def route_completion(self, answer: Message) -> CompletionUpdate | None:
        while True:
            question = await self.store.question(answer)
            decision = CompletionDecision(question, await self.model.decide(question.prompt)) if question else None
            self.work.open()
            try:
                updated = await self.store.apply(answer, decision)
                if isinstance(updated, ReprepareCompletion):
                    self.work.rollback()
                    continue
                if updated is None:
                    self.work.rollback()
                    return None
                self.work.after_commit(self.store.publish_effect(updated))
                if updated.assignment is not None:
                    self.work.after_commit(AsyncEffect(partial(self.delivery.deliver, updated.assignment)))
                self.work.commit()
                return updated
            except Exception:
                self.work.rollback()
                raise
