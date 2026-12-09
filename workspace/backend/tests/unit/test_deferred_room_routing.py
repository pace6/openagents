import asyncio
from dataclasses import replace

import pytest

from app.business.conversations import AppendedMessage, Message
from app.business.deferred_routing import DeferredDecision, DeferredRouting, DeferredUpdate, RouteDeferred
from tests.unit.test_room_completion import RecordingWork


class PendingRoute:
    def __init__(self, trace, message, candidates, answer=None):
        self.trace = trace
        self.request = DeferredRouting(message, candidates, "room")
        self.answer = answer
        self.copies = []

    def pending(self, message_id):
        self.trace.append("read")
        return self.request

    async def choose(self, request):
        self.trace.append("model")
        return self.answer

    def end_read(self):
        self.trace.append("end_read")

    async def save(self, request, decision, make_assignment, after_commit):
        self.trace.append(("save", decision.targets if decision else None))
        if decision is None:
            return None
        original = replace(request.message, metadata={**request.message.metadata, **decision.metadata})
        copy = None
        if decision.targets:
            draft = make_assignment(original, request.room_id, decision.targets)
            copy = AppendedMessage(Message(
                "copy", original.network_id, draft.type, draft.source, draft.target, original.timestamp + 1,
                draft.payload, draft.metadata, draft.visibility,
            ), ())
            self.copies.append(copy)
        return DeferredUpdate(original, copy)

    def publish_effect(self, update):
        return lambda: self.trace.append(("publish", update.message.id))

    async def deliver(self, assignment):
        pytest.fail("No assignment was saved")


@pytest.mark.parametrize("candidates", [("reviewer",), ()])
def test_deferred_routing_decides_before_its_write_and_only_publishes_a_decision(candidates):
    trace = []
    message = Message("post", "workspace", "workspace.message.posted", "human:alice", "channel/room", 100,
                      {"content": "Check this"}, {}, "channel")
    work = RecordingWork(trace)
    pending = PendingRoute(trace, message, candidates, DeferredDecision((), {"routing_decision": "stop"}))
    result = asyncio.run(RouteDeferred(work, pending, pending, pending).route_deferred(message.id))
    work.run_effects()

    assert trace == (["read", "model", "end_read", "open", ("save", ()), "commit", ("publish", "post")]
                     if candidates else ["read", "end_read", "open", ("save", None), "commit"])
    assert (result is not None) is bool(candidates)


def test_unclear_model_answer_leaves_a_choice_for_the_sender_without_a_copy():
    trace = []
    message = Message("post", "workspace", "workspace.message.posted", "human:ann@acme.test", "channel/room", 100,
                      {"content": "Check this", "sender_email": "ann@acme.test"}, {}, "channel")
    work = RecordingWork(trace)
    pending = PendingRoute(trace, message, ("agent-alpha", "agent-beta"), DeferredDecision((), {}))

    update = asyncio.run(RouteDeferred(work, pending, pending, pending).route_deferred(message.id))

    assert update.message.metadata["routing_choice"] == {
        "status": "pending", "requester_email": "ann@acme.test", "candidates": ["agent-alpha", "agent-beta"],
    }
    assert update.message.metadata["routing_decision"] == "ask"
    assert pending.copies == []
    assert update.assignment is None


def test_deferred_pick_stages_one_copy_as_the_sender_for_the_picked_agent_only():
    trace = []
    message = Message("post", "workspace", "workspace.message.posted", "human:ann@acme.test", "channel/room", 100,
                      {"content": "Publish this blog", "sender_name": "Ann"}, {"target_agents": ["__no_response__"]}, "channel")
    work = RecordingWork(trace)
    decision = DeferredDecision(("agent-beta",), {"routing_decision": "assign"})
    pending = PendingRoute(trace, message, ("agent-alpha", "agent-beta"), decision)

    update = asyncio.run(RouteDeferred(work, pending, pending, pending).route_deferred(message.id))

    [copy] = pending.copies
    assert update.assignment == copy
    assert (copy.message.source, copy.message.payload["content"], copy.message.payload["sender_name"]) == (
        message.source, "Publish this blog", "Ann",
    )
    assert copy.message.metadata["target_agents"] == ["agent-beta"]
    assert copy.message.metadata["routing_assignment"]["message_id"] == message.id
    assert update.message.metadata["target_agents"] == ["__no_response__"]
