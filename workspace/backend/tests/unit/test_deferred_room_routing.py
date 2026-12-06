import asyncio

import pytest

from app.business.conversations import Message
from app.business.deferred_routing import DeferredDecision, DeferredRouting, DeferredUpdate, RouteDeferred
from tests.unit.test_room_completion import RecordingWork


class PendingRoute:
    def __init__(self, trace, message, candidates):
        self.trace = trace
        self.request = DeferredRouting(message, candidates, "room")

    def pending(self, message_id):
        self.trace.append("read")
        return self.request

    async def choose(self, request):
        self.trace.append("model")
        return DeferredDecision(request.candidates, {"routing_decision": "assign"})

    def end_read(self):
        self.trace.append("end_read")

    async def save(self, request, decision, after_commit):
        self.trace.append(("save", decision.targets if decision else None))
        return DeferredUpdate(request.message, None) if decision else None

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
    pending = PendingRoute(trace, message, candidates)
    result = asyncio.run(RouteDeferred(work, pending, pending, pending).route_deferred(message.id))
    work.run_effects()

    assert trace == (["read", "model", "end_read", "open", ("save", candidates), "commit", ("publish", "post")]
                     if candidates else ["read", "end_read", "open", ("save", None), "commit"])
    assert (result is not None) is bool(candidates)
