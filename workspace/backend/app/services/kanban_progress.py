"""Kanban task classification, column position, and transition notices."""

import logging

from sqlalchemy import select

from app.config import config
from app.services import router_model
from app.services.event_store import EventMatch, EventStore, ExactTarget, Latest, Order, Service

logger = logging.getLogger(__name__)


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


def _next_task_position(db, workspace, status: str) -> int:
    """Append a card to the bottom of the target Kanban column."""
    from app.models import KanbanTask
    rows = db.execute(
        select(KanbanTask.position).where(
            KanbanTask.workspace_id == str(workspace.id),
            KanbanTask.status == status,
        )
    ).scalars().all()
    return (max(rows) + 1) if rows else 0


def _task_progress_prompt(task, latest_content, db, workspace, *, exclude_id=None):
    channel_target = f"channel/{task.channel_name}"
    recent = EventStore(db, workspace.id, Service()).read_messages(
        ExactTarget(channel_target), Latest(6, Order.NEWEST_BY_TIME), EventMatch(exclude_id=exclude_id),
    )
    recent.reverse()

    history_lines = []
    for evt in recent:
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
        title=task.title,
        description=(task.description or "(none)")[:1000],
        history=history,
        content=(latest_content or "")[:1000],
    )


def _classify_task_prompt(prompt, task_id) -> str:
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
        result = raw.lower()
        logger.info("Task classifier: %s (task=%s)", raw, task_id)
        if "need_input" in result:
            return "need_input"
        if "done" in result:
            return "done"
        return "in_progress"
    except Exception as e:
        logger.error("Task classifier failed, staying in_progress: %s", e)
        return "in_progress"


def _notify_task_transition(task, new_status: str, db, workspace, *, after_commit=None) -> None:
    """Notify when a card lands in Need Input or Done.

    Both states are things a person is waiting on away from the app — a card
    that cannot proceed without them, and work they asked for finishing — so
    both reach the phone as well as the inbox. Need Input travels under
    `approval`: it is the state that literally blocks on a human.
    """
    from app.services.notify import REASON_APPROVAL, REASON_TASK_COMPLETED, notify

    if new_status == "need_input":
        title = "Task needs your input"
        message = f"“{task.title}” is blocked and needs your input."
        priority = "high"
        reason = REASON_APPROVAL
    elif new_status == "done":
        title = "Task completed"
        who = task.assignee or "an agent"
        message = f"“{task.title}” was completed by {who}."
        priority = "normal"
        reason = REASON_TASK_COMPLETED
    else:
        return

    notify(
        db,
        str(workspace.id),
        source=(f"openagents:{task.assignee}" if task.assignee else "system:kanban"),
        title=title,
        message=message,
        priority=priority,
        channel_name=task.channel_name,
        reason=reason,
        after_commit=after_commit,
    )


def _task_has_pending_approval(db, workspace, task) -> bool:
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
