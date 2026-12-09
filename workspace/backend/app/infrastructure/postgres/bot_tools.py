"""PostgreSQL facts for bot tool invocations."""

from dataclasses import replace

from sqlalchemy import select

from app.business.bot_posts import BotPostingRoom
from app.business.bot_tools import BotRoomName, BotToolActor, ConnectorBotMembership, RunBotMembership
from app.infrastructure.postgres.access_resources import can_view_channel, resolve_message_sender
from app.infrastructure.postgres.conversations import _message, _scope_state
from app.models import Channel, ChannelMember, CloudAgentConfig, EventRecord, Node, WorkspaceMember
from app.services.event_store import Channels, ChatKind, EventMatch, ExactTarget, Latest, Order, POSTED, Projection, ReceiptId, Since


class PostgresBotToolIdentityFacts:
    def run_membership(self, configuration_id: str | None) -> RunBotMembership | None:
        db = _scope_state.get().store.db
        config = db.get(CloudAgentConfig, configuration_id)
        if config is None:
            return None
        workspace_id = str(config.workspace_id)
        member = db.get(WorkspaceMember, (workspace_id, config.agent_name))
        if member is None:
            return None
        return RunBotMembership(
            BotToolActor(config.id, workspace_id, config.agent_name, member.owner_email), member.status,
        )

    def connector_membership(self, workspace_id: str, agent_name: str) -> ConnectorBotMembership | None:
        member = _scope_state.get().store.db.get(WorkspaceMember, (workspace_id, agent_name))
        if member is None:
            return None
        return ConnectorBotMembership(member.status, str(member.node_id) if member.node_id is not None else None)

    def node_for_token(self, workspace_id: str, token: str) -> str | None:
        node = _scope_state.get().store.db.scalars(select(Node.id).where(
            Node.token == token, Node.workspace_id == workspace_id,
        )).one_or_none()
        return str(node) if node is not None else None


_ROOM_CHAT = EventMatch(chat=ChatKind.INCLUDING_MISSING, exclude_routing=True, unrecalled=True)


class PostgresBotRoomReads:
    def rooms(self, bot, requester, *, bot_self):
        db = _scope_state.get().store.db
        who = resolve_message_sender(db, bot.workspace_id, requester)
        if not bot_self and (who is None or (who.kind == "human" and not who.role)):
            return ()
        rows = db.scalars(select(Channel).join(ChannelMember, Channel.id == ChannelMember.channel_id).where(
            Channel.workspace_id == bot.workspace_id, ChannelMember.agent_name == bot.agent_name,
            Channel.status == "active",
        )).all()
        return tuple(BotRoomName(row.name, row.title) for row in rows if not row.name.startswith("dm:")
                     and (bot_self or can_view_channel(db, bot.workspace_id, who, row)))

    def activity(self, rooms, since):
        store = _scope_state.get().store
        return [(target.removeprefix("channel/"), count) for target, count, _ in
                store.summarize_messages_by_room(Channels(rooms), since, _ROOM_CHAT)]

    def recent(self, room, since, limit):
        store = _scope_state.get().store
        return tuple(_message(row) for row in store.read_messages(Channels((room,)), Since(since, limit), _ROOM_CHAT))

    def matches(self, rooms, words, offset, limit):
        store = _scope_state.get().store
        match = replace(_ROOM_CHAT, text_words=words)
        return tuple(_message(row) for row in store.read_messages(Channels(rooms), Latest(limit, offset=offset), match))


class PostgresBotPostingFacts:
    @staticmethod
    def _rooms(bot):
        return select(Channel).join(ChannelMember, ChannelMember.channel_id == Channel.id).where(
            Channel.workspace_id == bot.workspace_id, ChannelMember.agent_name == bot.agent_name,
            Channel.status == "active",
        )

    @staticmethod
    def _room(row):
        return BotPostingRoom(row.name, row.title, row.id, row.owner_email, row.visibility)

    def joined_rooms(self, bot):
        db = _scope_state.get().store.db
        rows = db.scalars(self._rooms(bot).order_by(Channel.created_at, Channel.id))
        return tuple(self._room(row) for row in rows)

    def joined_room(self, bot, name):
        row = _scope_state.get().store.db.scalars(self._rooms(bot).where(Channel.name == name)).one_or_none()
        return self._room(row) if row is not None else None

    def members(self, room):
        return tuple(_scope_state.get().store.db.scalars(
            select(ChannelMember.agent_name).where(ChannelMember.channel_id == room.id)))

    def message(self, bot, message_id):
        row = _scope_state.get().store.get_events(ReceiptId(message_id)).get(message_id)
        return _message(row) if row is not None else None

    def assistant_note_message(self, bot, message_id):
        from app.services import virtual_rooms

        db = _scope_state.get().store.db
        row = db.scalar(select(EventRecord).where(
            EventRecord.network_id == bot.workspace_id, EventRecord.id == message_id,
            EventRecord.type == POSTED, EventRecord.target.startswith(virtual_rooms.TARGET_PREFIX),
        ))
        if row is None:
            return None
        room = virtual_rooms.find(bot.workspace_id, row.target.removeprefix("channel/"))
        return _message(row) if room is not None and room.note == message_id else None

    def used_key(self, bot, target, key, since, limit):
        rows = _scope_state.get().store.read_events(
            ExactTarget(target), Since(since, limit, Order.NEWEST_BY_TIME),
            EventMatch(type=POSTED, source=f"openagents:{bot.agent_name}"), Projection.METADATA,
        )
        return any((row or {}).get("post_key") == key for row in rows)

    def assistant_note(self, bot, room):
        from app.services.virtual_rooms import find

        note = find(bot.workspace_id, room)
        return (note.bot, note.owner) if note is not None else None
