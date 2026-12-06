import asyncio

import pytest

from app.business.conversations import Message
from app.business.task_progress import TaskProgress, TaskProgressState
from tests.unit.test_room_completion import RecordingWork


class MemoryTasks:
    def __init__(self, trace, task):
        self.trace = trace
        self.task = task

    def read(self, message):
        self.trace.append("read")
        return self.task

    def prompt(self, message, task):
        return message.payload["content"]

    def end_read(self):
        self.trace.append("end_read")

    def move(self, task, status, *, notify, after_commit):
        self.trace.append(("move", status))
        if notify:
            after_commit(lambda: self.trace.append("notify"))

    async def classify(self, prompt, task_id):
        self.trace.append("model")
        return "done"


@pytest.mark.parametrize(("assignee", "approval", "expected"), [
    ("writer", False, ["model", "open", ("move", "done"), "commit", "notify"]),
    ("writer", True, ["open", ("move", "need_input"), "commit"]),
    ("reviewer", False, []),
])
def test_assigned_agent_post_moves_the_task_after_model_without_reply_correlation(assignee, approval, expected):
    trace = []
    tasks = MemoryTasks(trace, TaskProgressState("task", "in_progress", assignee, approval))
    message = Message("post", "workspace", "workspace.message.posted", "openagents:writer", "channel/task:1",
                      100, {"content": "Finished the work"}, {}, "channel")

    work = RecordingWork(trace)
    asyncio.run(TaskProgress(work, tasks, tasks).classify_post(message))
    work.run_effects()

    assert trace == ["read", "end_read", *expected]
