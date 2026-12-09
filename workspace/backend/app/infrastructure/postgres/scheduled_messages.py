"""Stage scheduled system chats through Room using the tick's session."""

from sqlalchemy import select

from app.infrastructure.postgres.access_identity import verify_workspace_access
from app.business.room_messages import RoomAddress, RoomMessageStaging, RoomPostMessage
from app.business.scheduling import RoutinePost
from app.infrastructure.postgres.conversations import _scope_state
from app.models import Workspace
from openagents.core.onm_events import Event


class PostgresScheduledMessages:
    def __init__(self, rooms: RoomMessageStaging, open_room_scope, schedule):
        self.rooms = rooms
        self.open_room_scope = open_room_scope
        self.schedule = schedule

    def workspace(self, workspace):
        scope = _scope_state.get()
        db = scope.store.db
        row = db.scalars(select(Workspace).where(Workspace.id == workspace)).one_or_none()
        # Keep the last Workspace lookup alive through Watch expiry. The session
        # otherwise holds clean rows weakly and could reload a different state.
        scope.scheduled_workspace = row
        return PostgresScheduledWorkspace(self, db, row) if row is not None else None


class PostgresScheduledWorkspace:
    def __init__(self, messages: PostgresScheduledMessages, db, workspace: Workspace):
        self.messages = messages
        self.db = db
        self.workspace = workspace

    def event_write_allowed(self):
        row = self.workspace
        # Room-scoped connection credentials can only post as their own agent.
        return verify_workspace_access(row, row.password_hash, None, db=self.db, min_role="member")

    async def stage(self, chat):
        payload = {"content": chat.content, "message_type": "chat"}
        if isinstance(chat, RoutinePost):
            payload.update(routine_id=chat.routine_id, routine_agent=chat.agent, source_channel=chat.source_room)
        event = Event(type="workspace.message.posted", source=chat.source, target=f"channel/{chat.room}",
                      payload=payload, metadata={"target_agents": [chat.agent]})
        message = RoomPostMessage(event.id, chat.workspace, event.type, event.source, RoomAddress(event.target),
                                  event.timestamp, event.payload, event.metadata, event.visibility)
        with self.messages.open_room_scope(self.db, chat.workspace, parent_owns_commit=True,
                                           schedule=self.messages.schedule, token=self.workspace.password_hash,
                                           bearer=None, collect_notices=False):
            await self.messages.rooms.stage_message(message)
