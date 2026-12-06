import asyncio

import pytest

from app.business.conversations import AsyncEffect, Message
from app.business.room_completion import CompletionQuestion, CompletionUpdate, ReprepareCompletion, RoomCompletion
from tests.unit.test_direct_messages import MemoryWork


class RecordingWork(MemoryWork):
    def __init__(self, trace):
        super().__init__()
        self.trace = trace

    def open(self):
        self.trace.append("open")
        super().open()

    def commit(self):
        self.trace.append("commit")
        super().commit()

    def rollback(self):
        if self.trace[-1] != "commit":
            self.trace.append("rollback")
        super().rollback()


class MemoryCompletion:
    def __init__(self, trace, updates):
        self.trace = trace
        self.updates = iter(updates)

    async def question(self, message):
        self.trace.append("read")
        return CompletionQuestion("root", 0, ("root:writer",), ("reviewer",), {"reply": message.id})

    async def decide(self, context):
        self.trace.append("model")
        assert context == {"reply": "answer"}
        return {"action": "next", "agent": "reviewer"}

    async def apply(self, answer, decision):
        self.trace.append("apply")
        assert answer.id == "answer"
        assert decision.result["agent"] == "reviewer"
        return next(self.updates)

    def publish_effect(self, update):
        return lambda: self.trace.append(("publish", update.reply.id))

    async def deliver(self, assignment):
        self.trace.append(("deliver", assignment.id))


@pytest.mark.parametrize("changed_while_routing", [False, True])
def test_completion_models_before_write_and_only_publishes_committed_update(changed_while_routing):
    trace = []
    reply = Message("answer", "workspace", "workspace.message.posted", "openagents:writer", "channel/room",
                    100, {"content": "Ready for review"}, {}, "channel")
    update = CompletionUpdate(reply)
    updates = [ReprepareCompletion(), update] if changed_while_routing else [update]
    store = MemoryCompletion(trace, updates)
    work = RecordingWork(trace)
    operation = RoomCompletion(work, store, store, store)

    assert asyncio.run(operation.route_completion(reply)) == update
    work.run_effects()
    retry = ["read", "model", "open", "apply", "rollback"] if changed_while_routing else []
    assert trace == retry + ["read", "model", "open", "apply", "commit", ("publish", "answer")]


def test_completion_registers_assignment_delivery_with_the_commit():
    trace = []
    reply = Message("answer", "workspace", "workspace.message.posted", "openagents:writer", "channel/room",
                    100, {"content": "Ready for review"}, {}, "channel")
    assignment = Message("assignment", "workspace", reply.type, reply.source, reply.target,
                         101, reply.payload, {"target_agents": ["reviewer"]}, reply.visibility)
    store = MemoryCompletion(trace, [CompletionUpdate(reply, assignment)])
    work = RecordingWork(trace)
    asyncio.run(RoomCompletion(work, store, store, store).route_completion(reply))

    assert trace == ["read", "model", "open", "apply", "commit"]
    publish, delivery = work.committed_effects
    assert isinstance(delivery, AsyncEffect)
    publish()
    asyncio.run(delivery.run())
    assert trace[-2:] == [("publish", reply.id), ("deliver", assignment.id)]
