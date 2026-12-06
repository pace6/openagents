"""Queue the follow-ups attached to the event HTTP response."""

from starlette.background import BackgroundTasks


def schedule_event_fanout(background_tasks: BackgroundTasks, workspace_id, snapshot):
    from app.services.push import fanout_for_event

    background_tasks.add_task(fanout_for_event, workspace_id, snapshot)
    if (snapshot["metadata"] or {}).get("routing_deferred"):
        from app.services.deferred_routing import route_deferred
        background_tasks.add_task(route_deferred, workspace_id, snapshot["id"])


def schedule_message_followups(background_tasks: BackgroundTasks, workspace_id, snapshot, *, builder_progress=None):
    from app.services.cloud_agent import invoke_cloud_agents
    from app.services.integrations import relay_for_event
    from app.services.watches import notify_watchers
    from app.services.workflow import advance_workflow

    background_tasks.add_task(invoke_cloud_agents, workspace_id, snapshot)
    if builder_progress is not None:
        background_tasks.add_task(builder_progress, workspace_id, snapshot)
    for followup in (advance_workflow, relay_for_event, notify_watchers):
        background_tasks.add_task(followup, workspace_id, snapshot)
