"""Stage a room and its first message for a request start or a task run, in the caller's unit of work."""

import asyncio
from dataclasses import asdict

from openagents.core.onm_events import Event
from openagents.core.onm_mods import EventRejected
from sqlalchemy import select

from app.business.room_lifecycle import RoomLifecycleRejected
from app.business.room_messages import RoomAddress, RoomMessageStaging, RoomPostMessage
from app.business.room_post_rules import PrivateRoomPostRefused
from app.business.room_routing import HumanMentionRule
from app.business.rooms import RoomLifecycleEvent, RoomLifecycleKind, RoomLifecyclePort
from app.business.sharing import PostedRequest
from app.infrastructure.postgres.access import PostgresSharedEventAccess
from app.infrastructure.postgres.conversations import _scope_state
from app.models import Channel, Workspace


def _store():
    return _scope_state.get().store


def _room_row(name):
    store = _store()
    return store.db.execute(select(Channel).where(
        Channel.workspace_id == store.workspace_id, Channel.name == name,
    )).scalar_one()


class _Kickoffs:
    def __init__(self, rooms: RoomLifecyclePort, posts: RoomMessageStaging, post_scope, schedule):
        self.rooms = rooms
        self.posts = posts
        self.post_scope = post_scope
        self.schedule = schedule

    def _stage_room(self, source, creation, metadata):
        store = _store()
        event = Event(type=RoomLifecycleKind.CREATE, source=source, target="core", payload=creation,
                      metadata=metadata)
        try:
            self.rooms.stage_create_room(RoomLifecycleEvent(
                event.id, str(store.workspace_id), RoomLifecycleKind.CREATE, event.source, event.target,
                event.timestamp, event.payload, event.metadata, getattr(event.visibility, "value", event.visibility),
            ))
        except RoomLifecycleRejected:
            return False
        return True

    def _stage_post(self, room, source, payload, metadata, *, token, leading_mention):
        """Stage the post as the message entry does; None when the room refuses it."""
        store = _store()
        event = Event(type="workspace.message.posted", source=source, target=f"channel/{room}",
                      payload=payload, metadata=metadata)
        message = RoomPostMessage(event.id, str(store.workspace_id), event.type, event.source,
                                  RoomAddress(event.target), event.timestamp, event.payload, event.metadata,
                                  event.visibility)
        rule = HumanMentionRule.LEADING_FIRST if leading_mention else HumanMentionRule.ANYWHERE
        try:
            with self.post_scope(store.db, store.workspace_id, parent_owns_commit=True, schedule=self.schedule,
                                 token=token, collect_notices=True):
                return asyncio.run(self.posts.stage_message(message, mention_rule=rule))
        except (EventRejected, PrivateRoomPostRefused):
            return None


class PostgresRequestRooms(_Kickoffs):
    def event_write_allowed(self):
        store = _store()
        return PostgresSharedEventAccess(store.db).event_write_allowed(store.db.get(Workspace, store.workspace_id))

    def stage_room(self, source, creation, metadata):
        return self._stage_room(source, creation, metadata)

    def link_service(self, room, service):
        _room_row(room).service_id = service

    def stage_post(self, post):
        store = _store()
        posted = self._stage_post(
            post.room, post.source,
            {"content": post.content, "sender_email": post.sender_email, "message_type": "chat"},
            {"sender_email": post.sender_email},
            token=store.db.get(Workspace, store.workspace_id).password_hash, leading_mention=post.leading_mention,
        )
        return PostedRequest(posted.message, tuple(posted.notices)) if posted is not None else None

    def keep_director(self, room, email):
        _room_row(room).director_email = email


class PostgresTaskRooms(_Kickoffs):
    def stage_room(self, name, title, master, agents, source):
        creation = {"name": name, "title": title, **({"master": master} if master is not None else {}),
                    "participants": list(agents)}
        return self._stage_room(source, creation, {})

    def stage_kickoff(self, room, source, content, attachments, agent, credential):
        payload = {"content": content, "message_type": "chat",
                   **({"attachments": [asdict(file) for file in attachments]} if attachments else {})}
        return self._stage_post(room, source, payload, {"target_agents": [agent]},
                                token=credential, leading_mention=True) is not None
