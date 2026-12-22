"""PostgreSQL facts for bot tool invocations."""

from dataclasses import replace
from datetime import timezone

from sqlalchemy import select

from app.business.access import Principal
from app.business.bot_tools import BotPeer, BotRoomName, BotToolActor, ConnectorBotMembership, RunBotMembership
from app.business.direct_messages import dm_session_id
from app.infrastructure.postgres.access_resources import (
    can_use_agent, can_view_channel, hidden_agent_names, resolve_message_sender,
)
from app.infrastructure.postgres.conversations import _message, _scope_state
from app.infrastructure.postgres.rooms import room_value
from app.models import (
    ApprovalRequest, Channel, ChannelMember, CloudAgentConfig, EventRecord, Node, User, WorkspaceMember, WorkspaceMembership,
)
from app.services.event_store import Channels, ChatKind, EventMatch, ExactTarget, Latest, Order, POSTED, Projection, Since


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


def held_message_ids(db, workspace_id: str, one: str, other: str) -> frozenset[str]:
    """The DMs between two addresses held for a person's approval and not approved, and their cards."""
    rows = db.execute(select(ApprovalRequest.policy_requirements, ApprovalRequest.request_event_id).where(
        ApprovalRequest.workspace_id == workspace_id, ApprovalRequest.channel_name == dm_session_id(one, other),
        ApprovalRequest.status != "approved",
    )).all()
    held = [(requirements["trigger_event_id"], card) for requirements, card in rows
            if (requirements or {}).get("trigger_event_id")]
    return frozenset(id_ for pair in held for id_ in pair if id_)


class PostgresBotPostingFacts:
    @staticmethod
    def _rooms(bot):
        return select(Channel).join(ChannelMember, ChannelMember.channel_id == Channel.id).where(
            Channel.workspace_id == bot.workspace_id, ChannelMember.agent_name == bot.agent_name,
            Channel.status == "active",
        )

    def joined_rooms(self, bot):
        db = _scope_state.get().store.db
        rows = db.scalars(self._rooms(bot).order_by(Channel.created_at, Channel.id))
        return tuple(room_value(db, row) for row in rows)

    def people(self, bot):
        from app.services.personal_assistant import is_yumi
        from app.services.room_roster import person_name, short_name

        db = _scope_state.get().store.db
        users = db.execute(select(User.id, User.email, User.display_name).join(
            WorkspaceMembership, WorkspaceMembership.user_id == User.id,
        ).where(WorkspaceMembership.workspace_id == bot.workspace_id)).all()
        people = [BotPeer(str(id_), person_name(email, name), f"human:{email.lower()}") for id_, email, name in users]
        members = db.scalars(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == bot.workspace_id, WorkspaceMember.status != "removed",
        )).all()
        me = Principal("agent", agent_name=bot.agent_name, owner_email=bot.owner_email)
        # A bot it may only see is not one it may start: the second check is the right to act.
        hidden = hidden_agent_names(db, bot.workspace_id, me, members)
        bots = [BotPeer(row.agent_name, short_name(row.display_name) or row.agent_name,
                        f"openagents:{row.agent_name}", True)
                for row in members if row.agent_name != bot.agent_name and row.agent_name not in hidden
                and not is_yumi(db, bot.workspace_id, row.agent_name)
                and can_use_agent(db, bot.workspace_id, me, row, include_thread_sharing=False)]

        def order(peer):
            return peer.name.casefold(), peer.id

        return (*sorted(people, key=order), *sorted(bots, key=order))

    def named_since(self, bot):
        # joined_at starts anew when the name goes to a new bot or owner (PostgresBotWorkspace.add_bot).
        member = _scope_state.get().store.db.get(WorkspaceMember, (bot.workspace_id, bot.agent_name))
        joined = member.joined_at if member is not None else None
        if joined is None:
            return 0
        return int((joined if joined.tzinfo else joined.replace(tzinfo=timezone.utc)).timestamp() * 1000)

    def held_messages(self, bot, other):
        db = _scope_state.get().store.db
        return held_message_ids(db, bot.workspace_id, f"openagents:{bot.agent_name}", other)

    def members(self, room):
        return tuple(_scope_state.get().store.db.scalars(
            select(ChannelMember.agent_name).where(ChannelMember.channel_id == room.id)))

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
