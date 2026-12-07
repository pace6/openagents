"""State changes for workflow callers that do not run the workflow."""

from sqlalchemy import select

from app.models import WorkflowRun


def cancel_run(db, workspace_id: str, channel_name: str) -> bool:
    """Terminally cancel any live (running/paused) run — e.g. task deleted."""
    runs = db.execute(select(WorkflowRun).where(
        WorkflowRun.workspace_id == str(workspace_id),
        WorkflowRun.channel_name == channel_name,
        WorkflowRun.status.in_(["running", "paused"]),
    )).scalars().all()
    for run in runs:
        run.status = "cancelled"
    db.flush()
    return bool(runs)
