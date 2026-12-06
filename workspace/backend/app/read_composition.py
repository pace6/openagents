"""Bind conversation operations and their adapters."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from inspect import iscoroutinefunction

from app.boundary.conversations import (
    bind_conversation_reads, bind_deferred_routing, bind_direct_messages,
    bind_message_staging, bind_room_completion, bind_room_messages,
    bind_task_progress, classify_task_post, post_hosted_direct_reply, post_hosted_room_reply, route_room_completion,
    run_with_async_effects, stage_produced_message,
)
from app.boundary import network_events
from app.business.conversations import ConversationReads
from app.business.deferred_routing import RouteDeferred
from app.business.direct_messages import DirectMessages
from app.business.network_events import RoomAgentWork, WorkspaceEvents
from app.business.room_completion import RoomCompletion
from app.business.room_messages import RoomMessages
from app.business.room_post_rules import RoomPostRules
from app.business.task_progress import TaskProgress
from app.database import SessionLocal
from app.infrastructure.direct_message_effects import DirectPostEffects
from app.infrastructure.postgres.conversations import (
    PostgresAssistantNotes, PostgresInbox, PostgresMessages, PostgresUnitOfWork, open_read_scope,
)
from app.infrastructure.postgres.direct_messages import PostgresDirectMessageContext
from app.infrastructure.postgres.deferred_routing import PostgresDeferredRouting
from app.infrastructure.postgres.network_events import PostgresAgentCommands, PostgresNetworkEvents, PostgresStopHistory
from app.infrastructure.postgres.room_completion import PostgresRoomCompletion
from app.infrastructure.postgres.room_messages import PostgresRoomPosting, open_room_post_scope
from app.infrastructure.postgres.task_progress import PostgresTaskProgress
from app.infrastructure.room_delivery import RoomDelivery
from app.services import completion_routing
from app.services.agent_commands import bind_agent_commands
from app.services.event_delivery import notify_hosted_reply, notify_posted_people, publish_event_snapshot
from app.services.message_staging import bind_message_writes


_effects = ThreadPoolExecutor(max_workers=1, thread_name_prefix="conversation-effects")


def schedule_effects(effect):
    if iscoroutinefunction(effect):
        raise TypeError("Async conversation effects require an async scheduler")
    _effects.submit(effect)


@contextmanager
def _background_scope(workspace_id, *, schedule):
    with SessionLocal() as db, open_read_scope(db, workspace_id, schedule=schedule):
        yield


def bind_read_ports():
    from app.services import cloud_agent

    async def invoke_hosted(workspace_id, event):
        await cloud_agent.invoke_cloud_agents(workspace_id, event)

    def schedule_parent_post(effect):
        if iscoroutinefunction(effect):
            cloud_agent._followup_executor.submit(lambda: asyncio.run(effect()))
        else:
            schedule_effects(effect)

    work = PostgresUnitOfWork(schedule_effects)
    commands = PostgresAgentCommands(work)
    network_events.bind_network_events(
        WorkspaceEvents(work, PostgresNetworkEvents(), commands),
        RoomAgentWork(work, commands, PostgresStopHistory()),
        open_read_scope,
    )
    bind_agent_commands(network_events.stage_agent_command, network_events.agent_work_stopped)
    messages = PostgresMessages(work)
    assistant_notes = PostgresAssistantNotes(work)
    bind_conversation_reads(
        ConversationReads(work, messages, PostgresInbox(work), assistant_notes),
        open_read_scope,
    )
    context = PostgresDirectMessageContext()
    http = DirectPostEffects(notify_posted_people, publish_event_snapshot)
    hosted = DirectPostEffects(notify_hosted_reply, partial(publish_event_snapshot, invalidate=False))
    direct = DirectMessages(work, messages, context, context, context)
    bind_direct_messages(
        direct,
        partial(open_read_scope, direct_effects=http),
        partial(open_read_scope, direct_effects=hosted),
    )
    cloud_agent.bind_direct_reply(post_hosted_direct_reply)
    room = PostgresRoomPosting(route_room_completion, classify_task_post)
    posts = RoomMessages(work, messages, RoomPostRules(room), room, room)
    bind_room_messages(posts, open_room_post_scope)
    bind_message_staging(posts, direct, open_read_scope, schedule_parent_post)

    def append_history(db, message):
        with open_read_scope(db, message.network_id):
            messages.append_history(message)

    def append_assistant_note(db, message):
        with open_read_scope(db, message.network_id):
            assistant_notes.append_note(message)

    bind_message_writes(stage_produced_message, append_history, append_assistant_note)
    delivery = RoomDelivery(invoke_hosted)
    run_routing = partial(run_with_async_effects, _background_scope)
    bind_room_completion(RoomCompletion(work, PostgresRoomCompletion(messages), completion_routing, delivery), run_routing)
    deferred = PostgresDeferredRouting(work, messages)
    bind_deferred_routing(RouteDeferred(work, deferred, deferred, delivery), run_routing)
    tasks = PostgresTaskProgress(work)
    bind_task_progress(TaskProgress(work, tasks, tasks), _background_scope)
    cloud_agent.bind_room_reply(post_hosted_room_reply, route_room_completion, classify_task_post)
