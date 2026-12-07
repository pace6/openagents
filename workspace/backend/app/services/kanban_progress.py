"""Kanban task classification, column position, and transition notices."""

import logging

from sqlalchemy import select

from app.business.task_progress import next_column_position, progress_prompt, status_from_classifier, transition_notification
from app.config import config
from app.services import router_model
from app.services.event_store import EventMatch, EventStore, ExactTarget, Latest, Order, Service

logger = logging.getLogger(__name__)


def next_task_position(db, workspace, status: str) -> int:
    """Append a card to the bottom of the target Kanban column."""
    from app.models import KanbanTask
    rows = db.execute(
        select(KanbanTask.position).where(
            KanbanTask.workspace_id == str(workspace.id),
            KanbanTask.status == status,
        )
    ).scalars().all()
    return next_column_position(rows)


def task_progress_prompt(task, latest_content, db, workspace, *, exclude_id=None):
    channel_target = f"channel/{task.channel_name}"
    recent = EventStore(db, workspace.id, Service()).read_messages(
        ExactTarget(channel_target), Latest(6, Order.NEWEST_BY_TIME), EventMatch(exclude_id=exclude_id),
    )
    return progress_prompt(task.title, task.description, latest_content, recent)


def classify_task_prompt(prompt, task_id) -> str:
    if not (config.ROUTER_LLM_ENABLED and router_model.get_router_api_key()):
        return "in_progress"
    try:
        client, provider = router_model.get_llm_client()
        model = router_model.get_router_model()
        if provider == "openai":
            resp = client.chat.completions.create(
                model=model, max_tokens=15,
                messages=[{"role": "user", "content": prompt}],
            )
            raw = resp.choices[0].message.content.strip()
        else:
            resp = client.messages.create(
                model=model, max_tokens=15,
                messages=[{"role": "user", "content": prompt}],
            )
            raw = router_model.anthropic_text(resp).strip()
        logger.info("Task classifier: %s (task=%s)", raw, task_id)
        return status_from_classifier(raw)
    except Exception as e:
        logger.error("Task classifier failed, staying in_progress: %s", e)
        return "in_progress"


def notify_task_transition(task, new_status: str, db, workspace, *, after_commit=None) -> None:
    """Notify when a card lands in Need Input or Done.

    Both states are things a person is waiting on away from the app — a card
    that cannot proceed without them, and work they asked for finishing — so
    both reach the phone as well as the inbox. Need Input travels under
    `approval`: it is the state that literally blocks on a human.
    """
    from app.services.notify import notify

    notice = transition_notification(task.title, task.assignee, new_status)
    if notice is None:
        return
    notify(
        db,
        str(workspace.id),
        source=(f"openagents:{task.assignee}" if task.assignee else "system:kanban"),
        title=notice.title,
        message=notice.message,
        priority=notice.priority,
        channel_name=task.channel_name,
        reason=notice.reason,
        after_commit=after_commit,
    )


def task_has_pending_approval(db, workspace, task) -> bool:
    from app.models import ApprovalRequest
    if not task.channel_name:
        return False
    return db.execute(
        select(ApprovalRequest.id).where(
            ApprovalRequest.workspace_id == str(workspace.id),
            ApprovalRequest.channel_name == task.channel_name,
            ApprovalRequest.status == "pending",
        )
    ).first() is not None
