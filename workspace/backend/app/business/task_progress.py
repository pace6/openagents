"""Move the task card after its assigned agent posts an update."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from app.business.conversations import Message, UnitOfWork


@dataclass(frozen=True)
class TaskProgressState:
    id: str
    status: str
    assignee: str | None
    approval_pending: bool

    def accepts(self, message: Message) -> bool:
        return bool(self.assignee and self.status != "done" and message.source == f"openagents:{self.assignee}")


class TaskProgressStore(Protocol):
    def read(self, message: Message) -> TaskProgressState | None: ...

    def prompt(self, message: Message, task: TaskProgressState) -> str: ...

    def end_read(self) -> None: ...

    def move(self, task: TaskProgressState, status: str, *, notify: bool,
             after_commit: Callable[[Callable[[], None]], None]) -> None: ...


class TaskProgressModel(Protocol):
    async def classify(self, prompt: str, task_id: str) -> str: ...


class TaskProgressPort(Protocol):
    async def classify_post(self, message: Message) -> None: ...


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
