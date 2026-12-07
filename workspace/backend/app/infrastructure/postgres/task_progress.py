"""Run the task classifier with no open database transaction."""

import asyncio

from sqlalchemy import select

from app.business.task_progress import TaskProgressState
from app.infrastructure.postgres.conversations import _scope_state
from app.models import KanbanTask, Workspace
from app.services import kanban_progress


def read_task_progress(db, workspace, room_name):
    task = db.scalar(select(KanbanTask).where(
        KanbanTask.workspace_id == workspace.id, KanbanTask.channel_name == room_name,
    ))
    if task is None:
        return None
    return TaskProgressState(task.id, task.status, task.assignee,
                             kanban_progress._task_has_pending_approval(db, workspace, task))


class PostgresTaskProgress:
    def __init__(self, work):
        self.work = work

    def read(self, message):
        store = _scope_state.get().store
        db = store.db
        workspace = db.get(Workspace, store.workspace_id)
        return read_task_progress(db, workspace, message.target.removeprefix("channel/"))

    def prompt(self, message, task):
        store = _scope_state.get().store
        db = store.db
        return kanban_progress._task_progress_prompt(db.get(KanbanTask, task.id),
            (message.payload or {}).get("content", ""), db, db.get(Workspace, store.workspace_id), exclude_id=message.id)

    def end_read(self):
        _scope_state.get().store.db.rollback()

    def move(self, task, status, *, notify, after_commit):
        store = _scope_state.get().store
        db = store.db
        row = db.scalar(select(KanbanTask).where(
            KanbanTask.workspace_id == store.workspace_id, KanbanTask.id == task.id,
        ).with_for_update())
        if row is None:
            return
        workspace = db.get(Workspace, store.workspace_id)
        row.status = status
        row.position = kanban_progress._next_task_position(db, workspace, status)
        self.work.write()
        if notify:
            kanban_progress._notify_task_transition(row, status, db, workspace, after_commit=after_commit)

    async def classify(self, prompt, task_id):
        return await asyncio.to_thread(kanban_progress._classify_task_prompt, prompt, task_id)
