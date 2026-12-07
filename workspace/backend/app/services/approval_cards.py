"""Read the linked Kanban task for the legacy staging paths."""

from sqlalchemy import select

from app.models import KanbanTask


def linked_task(db, workspace_id: str, channel_name: str) -> KanbanTask | None:
    if not channel_name.startswith("task:"):
        return None
    return db.scalars(select(KanbanTask).where(
        KanbanTask.workspace_id == workspace_id, KanbanTask.channel_name == channel_name,
    )).one_or_none()
