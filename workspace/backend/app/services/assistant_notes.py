"""Save a private note for a bot that belongs to the sender and source room."""

from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select

from app.business.conversations import Message
from app.models import Channel, ChannelMember, CloudAgentConfig, WorkspaceMember
from app.services import virtual_rooms
from app.access import role_at_least
from app.services.event_store import EventStore, MessageIds, RowConsistency, Viewer
from app.services.message_staging import append_assistant_note
from app.services.room_agents import is_guest_agent
from app.services.visibility import can_view_channel


def source_message(db, workspace, person, event_id, *, lock=False):
    if not person.is_human or not person.email or not role_at_least(person.role, "member"):
        raise HTTPException(403, "Only workspace members can send a note")
    row = EventStore(db, workspace.id, Viewer(person)).get_events(
        MessageIds((event_id,)), RowConsistency.FOR_UPDATE_REFRESH if lock else RowConsistency.SNAPSHOT,
    ).get(event_id)
    meta = (row.metadata_ or {}) if row else {}
    if (not row or not row.target.startswith("channel/") or row.visibility == "direct"
            or (row.payload or {}).get("message_type", "chat") != "chat"
            or any(meta.get(key) for key in ("recalled", "routing_assignment", "approval", "approval_id"))):
        raise HTTPException(404, "Room message not found")
    channel = db.scalar(select(Channel).where(
        Channel.workspace_id == workspace.id, Channel.name == row.target.removeprefix("channel/"),
        Channel.status != "deleted",
    ))
    if not channel or not can_view_channel(db, workspace.id, person, channel):
        raise HTTPException(404, "Room message not found")
    return row, channel


def _own_room_bots(db, workspace_id, channel, email):
    rows = db.execute(select(WorkspaceMember, CloudAgentConfig).join(
        ChannelMember, ChannelMember.agent_name == WorkspaceMember.agent_name,
    ).outerjoin(CloudAgentConfig, (CloudAgentConfig.workspace_id == WorkspaceMember.workspace_id)
                & (CloudAgentConfig.agent_name == WorkspaceMember.agent_name)).where(
        WorkspaceMember.workspace_id == workspace_id, ChannelMember.channel_id == channel.id,
        WorkspaceMember.owner_email == email, WorkspaceMember.status != "removed",
    ).order_by(WorkspaceMember.agent_name)).all()
    return [(member, config) for member, config in rows if not is_guest_agent(member) and (
        (config is not None and config.status == "active" and config.provider in ("hermes", "changbot", "grokbot", "dots"))
        or (config is None and not (member.agent_type or "").startswith("cloud:"))
    )]


def _occupied(workspace_id, anchor, bot, entry):
    return bool(entry and entry.get("delivered")) or virtual_rooms.pending(workspace_id, anchor, bot)


def candidates(db, workspace, person, event_id):
    row, channel = source_message(db, workspace, person, event_id)
    entries = (row.metadata_ or {}).get(virtual_rooms.ASSISTANTS) or {}
    return [{"name": bot.agent_name, "display_name": bot.display_name or bot.agent_name}
            for bot, _ in _own_room_bots(db, workspace.id, channel, person.email.lower())
            if not _occupied(workspace.id, row.id, bot.agent_name, entries.get(bot.agent_name))]


def send(db, workspace, person, event_id, bot_name: str, note: str):
    row, channel = source_message(db, workspace, person, event_id, lock=True)
    email = person.email.lower()
    owned = {bot.agent_name: (bot, cfg) for bot, cfg in _own_room_bots(db, workspace.id, channel, email)}
    if bot_name not in owned:
        raise HTTPException(403, "Choose your bot from this room")
    bot, cfg = owned[bot_name]
    meta = dict(row.metadata_ or {})
    entries = dict(meta.get(virtual_rooms.ASSISTANTS) or {})
    if _occupied(workspace.id, row.id, bot_name, entries.get(bot_name)):
        raise HTTPException(409, "This message was already sent to that bot")
    if not note.strip():
        raise HTTPException(422, "Enter a note")
    # Order successive attempts without exposing their room identifiers.
    previous_deadline = (entries.get(bot_name) or {}).get("pending_until", 0)
    created = max(virtual_rooms.now_ms(), previous_deadline - virtual_rooms.LIFETIME_MS + 1)
    room = virtual_rooms.VirtualRoom(
        name=virtual_rooms.new_name(row.id, bot_name), source=channel.name, anchor=row.id,
        owner=email, bot=bot_name, note=str(uuid4()), created=created,
        confirm_on_completion=bool(cfg and cfg.provider in ("hermes", "changbot")),
    )
    if not virtual_rooms.save(workspace.id, room, create=True):
        raise HTTPException(503, "Virtual rooms are temporarily unavailable")
    entries[bot_name] = {
        "display_name": bot.display_name or bot_name, "delivered": False, "pending_until": room.expires,
    }
    row.metadata_ = {**meta, virtual_rooms.ASSISTANTS: entries}
    event = Message(
        id=room.note, network_id=workspace.id, type="workspace.message.posted", source=f"human:{email}",
        target=room.target, payload={"content": note, "message_type": "chat", "sender_email": email},
        metadata={"target_agents": [bot_name], "acting_for": email},
        timestamp=room.created, visibility="channel",
    )
    append_assistant_note(db, event)
    db.commit()
    return event, row
