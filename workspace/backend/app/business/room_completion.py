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
    # Only final, correlated chat replies can start a continuation; a deleted one has nothing to hand on.
    return (not metadata.get('recalled')
            and (payload or {}).get('message_type', 'chat') == 'chat'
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
    # [DRIVEN-PORT]: CompletionStore.question(answer)
    async def question(self, answer: Message) -> CompletionQuestion | None:
        """Concept: the request a completed answer may advance, and its saved progress.
        Contract: reads the saved answer, its Workspace and room afresh, and returns the question for the
        model: the request, the results so far and the other agents the requester may already use. None
        when the answer cannot advance the request (not a final correlated chat reply, a stopped room, a
        newer person's message, an answer already counted, other agents still working, or no candidate).
        It takes no lock and rolls back what it read.
        """

    # [DRIVEN-PORT]: CompletionStore.apply(answer, decision, plan)
    async def apply(
        self, answer: Message, decision: CompletionDecision | None,
        plan: Callable[[Message, CompletionHandoff | None], CompletionUpdate],
    ) -> CompletionUpdate | ReprepareCompletion | None:
        """Concept: the request a completed answer may advance, and its saved progress.
        Contract: locks the room until commit and checks the request again. It returns ReprepareCompletion
        when the request moved on since the question was read, and None when the answer changes nothing.
        Otherwise it stages the request's progress on the request and the answer, appends the hidden
        assignment the plan makes for the chosen agent, still a room member it may use, and returns the
        update. A stop, a newer person's message or an access change since the question ends the request
        without an assignment. The caller owns commit.
        """

    # [DRIVEN-PORT]: CompletionStore.publish_effect(update)
    def publish_effect(self, update: CompletionUpdate) -> Callable[[], None]:
        """Concept: the request a completed answer may advance, and its saved progress.
        Contract: returns the effect that sends the updated answer, and the assignment when there is one, to
        the room's live clients; it runs after commit.
        """


class CompletionAccess(Protocol):
    def __call__(self, room: RoomRecord, agent: RoomAgent, requester: str) -> str:
        """The requester's grant to use an agent in a room ("yes" allows it), which Infrastructure's
        completion store checks before it offers or assigns the agent. Business Logic does not call it.
        """


class CompletionModel(Protocol):
    # [DRIVEN-PORT]: CompletionModel.decide(context)
    async def decide(self, context: dict) -> dict:
        """Concept: the model that chooses what happens after a completed answer.
        Contract: returns the model's action (next, ask, wait or stop) with the agent, task and reason, the
        text cut to size. It answers wait when continuation is not configured, when the model fails or
        answers out of form, and when it chooses next or ask without saying no person's input is needed.
        Not guaranteed: that a chosen agent is a candidate; Business Logic checks it.
        """


class RoomCompletionPort(Protocol):
    # [DRIVING-PORT]: RoomCompletionPort.route_completion(answer)
    async def route_completion(self, answer: Message) -> CompletionUpdate | None:
        """Use case: R5.4.
        Concept: choosing the next agent after an agent's answer completes its turn.
        Contract: reads the question and asks the model outside a unit of work, then, in one unit of work,
        applies the decision: when the request moved on meanwhile it rolls back and starts again; when the
        answer changes nothing it rolls back and returns None. Otherwise it commits the update, then sends
        it to live clients and delivers the hidden assignment to the chosen agent, and returns the update.
        Any error rolls back. It runs after the answer's commit, in its own unit of work, through the
        startup wiring's follow-up runner, which logs a failure. Boundary (app/boundary/conversations.py),
        Infrastructure (app/infrastructure/postgres/room_messages.py) and the hosted runtime
        (app/services/cloud_agent.py) start it.
        """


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
