"""Running a board task, through in-memory driven ports."""

import pytest

from app.business.task_assignment import TaskAssignment, TaskCaller, TaskCard, WorkflowPlan
from tests.fakes.issues import MemoryWork
from tests.unit.shared_facts import MemoryAgents, MemoryRooms, agent_value


class MemoryCards:
    def __init__(self, work, card):
        self.work = work
        self.cards = {card.id: card}

    def task(self, task_id):
        return self.cards.get(task_id)

    def next_position(self, status):
        return 0

    def save(self, card):
        self.cards[card.id] = card
        self.work.stage(("card", card.channel_name))


class MemoryTaskRooms:
    def __init__(self, work, failure):
        self.work = work
        self.failure = failure

    def stage_room(self, name, title, master, agents, source):
        self.work.stage(("room", name, tuple(agents)))
        return True

    def stage_kickoff(self, room, source, content, attachments, agent, credential):
        raise RuntimeError(self.failure)


class NoIssueWork:
    def context(self, issue_id, knowledge_ids):
        return ""

    def attachments(self, issue_id, file_ids):
        return []


class MemoryWorkflows:
    def __init__(self, failure):
        self.failure = failure

    def workflow(self, workflow_id):
        return WorkflowPlan(workflow_id, ({"id": "check", "name": "Check", "instruction": "Check",
                                          "assignee": {"kind": "agent", "agent": "agent-alpha"}},))

    def resume_or_restart(self, room, workflow_id, prev_output, attachments):
        raise RuntimeError(self.failure)


def card(workflow):
    return TaskCard(id="probe", issue_id=None, title="Probe task", description="", status="backlog",
                    assignee="agent-alpha", workflow_id="workflow-probe" if workflow else None, knowledge_ids=(),
                    file_ids=(), created_by="human:user", channel_name=None, priority="normal", position=0,
                    created_at=None, updated_at=None)


@pytest.mark.parametrize("workflow,failure", [
    (False, "kickoff unavailable"), (True, "workflow start unavailable"),
], ids=["plain", "workflow"])
def test_task_room_and_its_agent_stay_committed_when_the_kickoff_fails(workflow, failure):
    work = MemoryWork()
    cards = MemoryCards(work, card(workflow))
    operation = TaskAssignment(work, cards, MemoryAgents([agent_value("agent-alpha")]), MemoryRooms(),
                               MemoryTaskRooms(work, failure), NoIssueWork(), MemoryWorkflows(failure))
    caller = TaskCaller("human:owner@example.test", True, "workspace-token", None)
    with pytest.raises(RuntimeError, match=failure):
        operation.assign_task(caller, "probe", None)
    assert work.commits == [[("room", "task:probe", ("agent-alpha",))]]
    assert ("card", "task:probe") in work.rollbacks[-1]
