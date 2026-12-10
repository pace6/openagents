"""Move the task card after its assigned agent posts an update."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from app.business.conversations import Message, UnitOfWork


_TASK_CLASSIFIER_PROMPT = """\
You are tracking a long-running task on a Kanban board. An agent is working on \
the task in a thread. From the task and the agent's LATEST message, decide the \
task's current column.

Task title: {title}
Task description:
{description}

Recent thread (oldest → newest):
{history}

Agent's LATEST message:
{content}

Choose EXACTLY ONE status:
- done         → the task is fully complete; the agent delivered the final \
result and nothing remains to do.
- need_input   → the agent is blocked and needs a human to decide, clarify, \
approve, or provide something (credentials, a choice, missing info) before it \
can continue.
- in_progress  → the agent is still actively working or reporting intermediate \
progress.

Be conservative: pick "done" only when the work is clearly finished, and \
"need_input" only when the agent explicitly needs a human to act. When unsure, \
pick "in_progress".

Output EXACTLY one line, lowercase, no punctuation or explanation:
status:done
status:need_input
status:in_progress"""


def next_column_position(positions: list[int]) -> int:
    return max(positions) + 1 if positions else 0


def progress_prompt(title, description, latest_content, recent) -> str:
    history_lines = []
    for evt in reversed(recent):
        payload = evt.payload or {}
        if payload.get("message_type", "chat") in ("thinking", "status", "todos", "approval", "artifact"):
            continue
        source = evt.source or ""
        if source.startswith("human:"):
            label = "human"
        elif source.startswith("openagents:"):
            label = source[len("openagents:"):]
        else:
            label = source
        text = (payload.get("content") or "")[:500]
        history_lines.append(f"[{label}] {text}")
    history = "\n".join(history_lines) if history_lines else "(no prior messages)"

    return _TASK_CLASSIFIER_PROMPT.format(
        title=title,
        description=(description or "(none)")[:1000],
        history=history,
        content=(latest_content or "")[:1000],
    )


def status_from_classifier(raw: str) -> str:
    result = raw.lower()
    if "need_input" in result:
        return "need_input"
    if "done" in result:
        return "done"
    return "in_progress"


@dataclass(frozen=True)
class TaskTransition:
    title: str
    message: str
    priority: str
    reason: str


def transition_notification(title: str, assignee: str | None, status: str) -> TaskTransition | None:
    if status == "need_input":
        return TaskTransition("Task needs your input", f"“{title}” is blocked and needs your input.", "high", "approval")
    if status == "done":
        who = assignee or "an agent"
        return TaskTransition("Task completed", f"“{title}” was completed by {who}.", "normal", "task_completed")
    return None


@dataclass(frozen=True)
class TaskProgressState:
    id: str
    status: str
    assignee: str | None
    approval_pending: bool

    def accepts(self, message: Message) -> bool:
        return bool(self.assignee and self.status != "done" and message.source == f"openagents:{self.assignee}")


class TaskProgressStore(Protocol):
    # [DRIVEN-PORT]: TaskProgressStore.read(message)
    def read(self, message: Message) -> TaskProgressState | None:
        """Concept: the Kanban task a room works on, and its column.
        Contract: returns the task of the message's room with its status, assignee and whether an approval
        holds it; None when the room has no task. No lock.
        """

    # [DRIVEN-PORT]: TaskProgressStore.prompt(message, task)
    def prompt(self, message: Message, task: TaskProgressState) -> str:
        """Concept: the Kanban task a room works on, and its column.
        Contract: returns the classifier prompt from the task, the room's recent messages and the post's
        content. No lock.
        """

    # [DRIVEN-PORT]: TaskProgressStore.end_read()
    def end_read(self) -> None:
        """Concept: the Kanban task a room works on, and its column.
        Contract: rolls back the reads, so no transaction stays open while the model runs.
        """

    # [DRIVEN-PORT]: TaskProgressStore.move(task, status, *, notify, after_commit)
    def move(self, task: TaskProgressState, status: str, *, notify: bool,
             after_commit: Callable[[Callable[[], None]], None]) -> None:
        """Concept: the Kanban task a room works on, and its column.
        Contract: locks the task until commit and stages it at the bottom of the status's column; when
        notify, stages the notification of a move to Need Input or Done, with its push after commit.
        Nothing for a task that is gone. The caller owns commit.
        """


class TaskProgressModel(Protocol):
    # [DRIVEN-PORT]: TaskProgressModel.classify(prompt, task_id)
    async def classify(self, prompt: str, task_id: str) -> str:
        """Concept: the model that reads a task's column from its agent's latest post.
        Contract: returns done, need_input or in_progress; in_progress when model routing is off or the
        model fails.
        """


class TaskProgressPort(Protocol):
    # [DRIVING-PORT]: TaskProgressPort.classify_post(message)
    async def classify_post(self, message: Message) -> None:
        """Use case: I3.3.
        Concept: moving a Kanban task's card after its assigned agent posts in the task's room.
        Contract: for a post by the task's assignee on a task not done, asks the model for the column,
        outside a unit of work; a task held by an approval goes to Need Input without the model. When the
        column changes, in one unit of work it moves the card, notifying unless an approval holds it, and
        commits. Any error rolls back. It runs after the post's commit, in its own unit of work, through
        the startup wiring's follow-up runner, which logs a failure. Boundary
        (app/boundary/conversations.py), Infrastructure (app/infrastructure/postgres/room_messages.py) and
        the hosted runtime (app/services/cloud_agent.py) start it.
        """


class TaskProgress:
    def __init__(self, work: UnitOfWork, tasks: TaskProgressStore, model: TaskProgressModel):
        self.work = work
        self.tasks = tasks
        self.model = model

    async def classify_post(self, message: Message) -> None:
        try:
            task = self.tasks.read(message)
            if task is None or not task.accepts(message):
                return
            prompt = None if task.approval_pending else self.tasks.prompt(message, task)
        finally:
            self.tasks.end_read()
        status = await self.model.classify(prompt, task.id) if prompt is not None else "need_input"
        if task.status == status:
            return

        self.work.open()
        try:
            self.tasks.move(task, status, notify=not task.approval_pending, after_commit=self.work.after_commit)
            self.work.commit()
        except Exception:
            self.work.rollback()
            raise
