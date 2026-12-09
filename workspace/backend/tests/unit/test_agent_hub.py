"""Hub rules with the Workspace fact and room-read ports in memory."""

import pytest

from app.business.access import Principal
from app.business.agent_hub import AgentHub, HubAgent, HubError
from app.business.conversations import Message, Page
from tests.unit.shared_facts import MemoryAccess, MemoryRooms
from tests.unit.test_room_lifecycle import room_value


PERSON = "test@example.com"
VIA = "API key ?Muse?"


class MemoryHubFacts:
    def usable_agents(self, person):
        assert person == PERSON
        return (HubAgent("agent-alpha", "online"),)


class MemoryRoomRead:
    def __init__(self, messages):
        self.messages = messages

    def read_room(self, request):
        return Page(list(self.messages))


def test_delegate_plans_the_room_master_and_a_task_with_the_selected_mention():
    hub = AgentHub(MemoryRooms(), MemoryHubFacts(), MemoryAccess(), MemoryRoomRead(()), lambda: 100)
    plan = hub.plan_delegation(PERSON, "Summarize the open issues", ("agent-alpha",), None, VIA)

    assert plan.agents == ("agent-alpha",)
    assert plan.room["master"] == "agent-alpha"
    assert plan.payload["sender_email"] == PERSON
    assert plan.payload["content"] == "@agent-alpha Summarize the open issues"
    assert plan.payload["mentions"] == ["agent-alpha"] and plan.payload["hub_client"] == VIA


@pytest.mark.parametrize(("task", "agents", "status"), [
    pytest.param("x", ("nobody",), 404, id="unknown-agent"),
    pytest.param("   ", (), 400, id="empty-task"),
])
def test_delegate_refuses_an_empty_task_or_an_unknown_agent(task, agents, status):
    hub = AgentHub(MemoryRooms(), MemoryHubFacts(), MemoryAccess(), MemoryRoomRead(()), lambda: 100)

    with pytest.raises(HubError) as refused:
        hub.plan_delegation(PERSON, task, agents, None, VIA)

    assert refused.value.status == status
    if agents:
        assert "agent-alpha" in refused.value.message


@pytest.mark.parametrize(("task", "answer", "expected_state", "kind"), [
    pytest.param("Summarize the open issues", None, "waiting", "person", id="waiting"),
    pytest.param("Ping", "Pong", "replied", "agent", id="replied"),
])
def test_check_thread_distinguishes_waiting_from_an_agent_reply(task, answer, expected_state, kind):
    room = room_value()
    viewer = Principal("human", email=PERSON)
    human = Message("task", "workspace", "workspace.message.posted", f"human:{PERSON}", "channel/room", 1,
                    {"content": f"@agent-alpha {task}"}, {}, "channel")
    if answer is None:
        messages = [human]
    else:
        bot = Message("reply", "workspace", "workspace.message.posted", "openagents:agent-alpha", "channel/room", 2,
                      {"content": answer, "message_type": "chat"}, {}, "channel")
        messages = [bot, human]
    hub = AgentHub(MemoryRooms((room,)), MemoryHubFacts(), MemoryAccess(), MemoryRoomRead(messages), lambda: 100)

    state = hub.check_thread(viewer, room.name, 20)

    assert state.state == expected_state
    assert state.messages[-1].kind == kind
    if answer is None:
        assert state.messages[-1].content.endswith(task)
    else:
        assert state.messages[-1].content == answer
