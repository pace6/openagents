"""PostgreSQL reads and writes for running a board task."""

from dataclasses import asdict

from sqlalchemy import select

from app.access import resolve_current_user, verify_workspace_access
from app.business.issues import issue_author
from app.business.task_assignment import TaskCard, WorkflowPlan
from app.infrastructure.postgres.access_resources import resolve_principal
from app.infrastructure.postgres.conversations import _scope_state
from app.models import KanbanTask, Workflow, Workspace, WorkspaceMember


def _store():
    return _scope_state.get().store


def _row(task_id):
    store = _store()
    return store.db.execute(select(KanbanTask).where(
        KanbanTask.id == task_id, KanbanTask.workspace_id == str(store.workspace_id),
    )).scalar_one_or_none()


def _card(row) -> TaskCard:
    return TaskCard(
        id=row.id, issue_id=row.issue_id, title=row.title, description=row.description, status=row.status,
        assignee=row.assignee, workflow_id=row.workflow_id, knowledge_ids=tuple(row.knowledge_ids or ()),
        file_ids=tuple(row.file_ids or ()), created_by=row.created_by, channel_name=row.channel_name,
        priority=row.priority, position=row.position, created_at=row.created_at, updated_at=row.updated_at,
    )


class PostgresTaskCards:
    def task(self, task_id):
        row = _row(task_id)
        return _card(row) if row is not None else None

    def next_position(self, status):
        store = _store()
        rows = store.db.execute(select(KanbanTask.position).where(
            KanbanTask.workspace_id == str(store.workspace_id), KanbanTask.status == status,
        )).scalars().all()
        return (max(rows) + 1) if rows else 0

    def save(self, card):
        row = _row(card.id)
        row.channel_name, row.assignee, row.status, row.position = (
            card.channel_name, card.assignee, card.status, card.position)
        _store().db.flush()


class PostgresTaskIssueWork:
    """Issues' own entries for a task's issue, called in the task's unit of work."""

    def __init__(self, issues, discussion):
        self.issues = issues
        self.discussion = discussion

    def write_allowed(self, caller):
        store = _store()
        return bool(verify_workspace_access(store.db.get(Workspace, store.workspace_id), caller.credential,
                                            caller.authorization, store.db, min_role="member"))

    def author(self, caller):
        user = resolve_current_user(_store().db, caller.authorization)
        author = issue_author(user.email if user else None, getattr(user, "display_name", None),
                              caller.source or "human:user")
        return author.source if author is not None else None

    def machine(self, caller):
        store = _store()
        return resolve_principal(store.db, store.db.get(Workspace, store.workspace_id), caller.credential,
                                 caller.authorization).machine

    def issue(self, issue_id):
        return self.issues.read_issue_record(issue_id).status

    def request_right(self, issue_id, agent, email):
        store = _store()
        member = store.db.get(WorkspaceMember, (str(store.workspace_id), agent))
        return self.discussion.request_access(self.issues.read_issue_record(issue_id), member, email)

    def link(self, issue_id, room):
        self.discussion.stage_task_work_link(issue_id, room)

    def context(self, issue_id, knowledge_ids):
        return self.discussion.task_context(issue_id, list(knowledge_ids))

    def attachments(self, issue_id, file_ids):
        return self.discussion.task_attachments(issue_id, list(file_ids))


class PostgresWorkflows:
    def workflow(self, workflow_id):
        row = self._row(workflow_id)
        return WorkflowPlan(row.id, tuple(row.steps or ())) if row is not None else None

    def resume_or_restart(self, room, workflow_id, prev_output, attachments):
        from app.services.workflow import resume_or_restart

        store = _store()
        resume_or_restart(store.db, store.db.get(Workspace, store.workspace_id), room, self._row(workflow_id),
                          prev_output, attachments=[asdict(file) for file in attachments])

    def _row(self, workflow_id):
        store = _store()
        return store.db.execute(select(Workflow).where(
            Workflow.id == workflow_id, Workflow.workspace_id == str(store.workspace_id),
        )).scalar_one_or_none()
