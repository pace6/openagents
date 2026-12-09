"""Decide and record the next assignment after an answer has committed."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import Protocol

from app.business.conversations import AsyncEffect, Delivery, Message, UnitOfWork
from app.business.direct_messages import NO_RESPONSE
from app.business.rooms import RoomAgent, RoomRecord


def bounded(value, limit=12000):
    text = str(value or '')
    if len(text) <= limit:
        return text
    # Handoffs/findings commonly occur at the end of a long result.
    return text[:limit // 2] + '\n[...middle omitted...]\n' + text[-limit // 2:]


def can_advance_completion(payload, metadata, response_mode):
    # Only final, correlated chat replies can start a continuation.
    return ((payload or {}).get('message_type', 'chat') == 'chat'
            and metadata.get('status_kind') == 'completed' and bool(metadata.get('in_reply_to'))
            and response_mode != 'passive')


def normalize_completion_decision(decision, eligible_agents):
    action = decision.get('action')
    task = bounded(decision.get('task'), 2000)
    selected = decision.get('agent')
    if action == 'next' and (selected not in eligible_agents or not task.strip()):
        action = 'ask'
    return action, bounded(decision.get('reason'), 500), selected, task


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


@dataclass(frozen=True)
class CompletionHandoff:
    id: str
    room_id: str
    agent: str
    instructions: dict[str, str]


def plan_completion_update(reply: Message, handoff: CompletionHandoff | None) -> CompletionUpdate:
    if handoff is None:
        return CompletionUpdate(reply)
    metadata = reply.metadata or {}
    orchestration = metadata["orchestration"]
    agent = handoff.agent
    targets = [agent]
    instructions = dict(handoff.instructions)
    instructions[agent] = (instructions.get(agent, "") + "\nNext task for this request: " + orchestration["task"]).strip()
    assignment = replace(reply, id=handoff.id, timestamp=reply.timestamp + 1, metadata={
        "routing_assignment": {"message_id": reply.id, "agent": agent, "agents": targets,
                               "thread_id": handoff.room_id, "automatic": True},
        "target_agents": targets,
        "orchestration": orchestration,
        "requester_email": metadata.get("requester_email"),
        "cloud_agent_depth": metadata.get("cloud_agent_depth", 0),
        "thread_agent_instructions": instructions,
    })
    return CompletionUpdate(replace(reply, metadata={**metadata, "target_agents": [NO_RESPONSE]}), assignment)


class CompletionStore(Protocol):
    async def question(self, answer: Message) -> CompletionQuestion | None: ...

    async def apply(
        self, answer: Message, decision: CompletionDecision | None,
        plan: Callable[[Message, CompletionHandoff | None], CompletionUpdate],
    ) -> CompletionUpdate | ReprepareCompletion | None: ...

    def publish_effect(self, update: CompletionUpdate) -> Callable[[], None]: ...


class CompletionAccess(Protocol):
    def __call__(self, room: RoomRecord, agent: RoomAgent, requester: str) -> str: ...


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
                updated = await self.store.apply(answer, decision, plan_completion_update)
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
