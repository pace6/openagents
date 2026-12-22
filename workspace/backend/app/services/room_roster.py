# -*- coding: utf-8 -*-
"""
Who is in the room, said to a bot each time it is called.

A bot from elsewhere (Pixel Bot, Hermes, Grok Bot) only ever saw the
transcript: the names of whoever had spoken lately, nothing about who owns
it, who else is in the thread, or whether the person calling it is its owner.
In a team chat where everyone brings their own bot that is the first thing a
bot needs: its owner's word is an instruction, a teammate's is a request.

``room_note`` returns a short block for the run's input:

    Who is in this room (#sales):
    People: Somchai (id 5f0c…, your owner), Somying (id 81d2…)
    Bots: Nok (you, owned by Somchai), Grok (owned by Somying)
    This message is from Somying (id 81d2…), a teammate, not your owner.

In a direct message to the bot the block is that last line alone.

A person's name comes with their Workspace id, which tells two people of one
name apart and is what workspace_post_message and an issue's assignee take
(#190). Never email addresses: the block goes to services the team does
not run (xAI, somebody's own Hermes). Who sent the message is believed only when the server stamped
it (``acting_for`` is written for a signed-in sender and dropped from what a
client sends); otherwise the note says the sender is not known.
"""

import re
from typing import Optional

from sqlalchemy import select

_MAX_PEOPLE = 30
_MAX_BOTS = 20


def _norm(email) -> str:
    return (email or "").strip().lower() if isinstance(email, str) else ""


def _flat(name: str) -> str:
    """One short run of text: no line breaks or brackets to fake transcript lines."""
    return re.sub(r"[\s\[\]()]+", " ", name or "").strip()[:40]


short_name = _flat


def person_name(email: str, display_name: Optional[str]) -> str:
    """A person as bots see them: their profile name, without any address in it, else the front of their address."""
    return _flat(re.sub(r"\S+@\S+", " ", display_name or "")) or _flat(email.split("@", 1)[0]) or "someone"


def _people_ids(db, emails) -> dict:
    from app.models import User

    rows = db.execute(select(User.email, User.id).where(User.email.in_([e for e in emails if e]))).all()
    return {_norm(email): str(id_) for email, id_ in rows}


def _people_names(db, emails) -> dict:
    from app.models import User

    emails = [e for e in emails if e]
    if not emails:
        return {}
    rows = db.execute(select(User.email, User.display_name).where(User.email.in_(emails))).all()
    names = {_norm(e): n for e, n in rows}
    return {e: person_name(e, names.get(e)) for e in emails}


def _room_people(db, workspace_id: str, channel, limit: Optional[int] = _MAX_PEOPLE) -> list:
    """Emails of the people who can read the thread, owner first."""
    from app.models import User, WorkspaceMembership
    from app.services.access_model import channel_participant_emails

    owner = _norm(channel.owner_email)
    if (channel.visibility or "public") == "public":
        emails = db.execute(
            select(User.email)
            .join(WorkspaceMembership, WorkspaceMembership.user_id == User.id)
            .where(WorkspaceMembership.workspace_id == workspace_id)
        ).scalars().all()
    else:
        emails = list(channel_participant_emails(db, channel))
    ordered = ([owner] if owner else []) + sorted({_norm(e) for e in emails} - {owner, ""})
    return ordered if limit is None else ordered[:limit]


def _channel(db, workspace_id: str, channel_target: str):
    from app.models import Channel

    name = channel_target[len("channel/"):] if channel_target.startswith("channel/") else channel_target
    if not name:
        return None
    return db.execute(
        select(Channel).where(Channel.workspace_id == workspace_id, Channel.name == name)
    ).scalar_one_or_none()


def verified_sender(source: Optional[str], metadata: Optional[dict]) -> Optional[str]:
    """The sender's email when the server vouches for it, else None."""
    source = source or ""
    if not source.startswith("human:"):
        return None
    email = _norm(source[len("human:"):])
    stamped = _norm((metadata or {}).get("acting_for"))
    return email if email and "@" in email and email == stamped else None


def room_note(db, workspace_id: str, channel_target: str, agent_name: str,
              source: Optional[str], metadata: Optional[dict]) -> str:
    """The block above, who wrote for the bot's own DM, or '' for anything else."""
    from app.models import ChannelMember, WorkspaceMember

    if channel_target == f"openagents:{agent_name}":
        return _dm_note(db, db.get(WorkspaceMember, (str(workspace_id), agent_name)), source, metadata)
    channel = _channel(db, str(workspace_id), channel_target or "")
    if channel is None:
        return ""

    bots = db.execute(
        select(WorkspaceMember)
        .join(ChannelMember, ChannelMember.agent_name == WorkspaceMember.agent_name)
        .where(
            ChannelMember.channel_id == channel.id,
            WorkspaceMember.workspace_id == str(workspace_id),
        )
    ).scalars().all()
    bots = [b for b in bots if (b.status or "") != "removed"]
    me = db.get(WorkspaceMember, (str(workspace_id), agent_name))
    if me is not None and all(b.agent_name != agent_name for b in bots):
        bots.insert(0, me)
    bots = bots[:_MAX_BOTS]

    my_owner = _norm(me.owner_email) if me is not None else ""
    people = _room_people(db, str(workspace_id), channel)
    sender = verified_sender(source, metadata)
    names = _people_names(db, set(people) | {_norm(b.owner_email) for b in bots} | {my_owner, sender or ""})

    ids = _people_ids(db, {*people, sender or ""})

    def person(email: str) -> str:
        label = names.get(email) or "someone"
        notes = [f"id {ids[email]}"] if email in ids else []
        if email and email == my_owner:
            notes.append("your owner")
        return f"{label} ({', '.join(notes)})" if notes else label

    def bot(b) -> str:
        label = _flat(b.display_name or "") or b.agent_name
        notes = []
        if b.agent_name == agent_name:
            notes.append("you")
        owner = _norm(b.owner_email)
        if owner:
            notes.append(f"owned by {names.get(owner) or 'someone'}")
        return f"{label} ({', '.join(notes)})" if notes else label

    title = _flat(channel.title or "") or channel.name
    lines = [f"Who is in this room (#{title}):"]
    if people:
        lines.append("People: " + ", ".join(person(e) for e in people))
    if bots:
        lines.append("Bots: " + ", ".join(bot(b) for b in bots))

    if (source or "").startswith("openagents:"):
        caller = (source or "")[len("openagents:"):]
        other = next((b for b in bots if b.agent_name == caller), None)
        lines.append(f"This message is from the bot {bot(other) if other else caller}.")
    elif sender:
        lines.append(_sender_line(names, ids, sender, my_owner))
    else:
        lines.append("Who sent this message is not verified.")
    return "\n".join(lines)


def _sender_line(names: dict, ids: dict, sender: str, my_owner: str) -> str:
    who = names.get(sender) or "someone"
    if sender in ids:
        who += f" (id {ids[sender]})"
    if not my_owner:
        return f"This message is from {who}."
    return f"This message is from {who}, " + ("your owner." if sender == my_owner else "a teammate, not your owner.")


def _dm_note(db, me, source: Optional[str], metadata: Optional[dict]) -> str:
    sender = verified_sender(source, metadata)
    if sender is None:
        return ""
    return _sender_line(_people_names(db, {sender}), _people_ids(db, {sender}), sender,
                        _norm(me.owner_email) if me is not None else "")


def safe_room_note(db, workspace_id, channel_target, agent_name, source, metadata) -> str:
    """room_note, or '' if it fails: the roster never stops a bot from answering."""
    import logging

    try:
        return room_note(db, str(workspace_id), channel_target or "", agent_name, source, metadata)
    except Exception as e:  # pragma: no cover - defensive
        logging.getLogger(__name__).warning("room_roster: no note for %s: %s", agent_name, e)
        try:
            db.rollback()
        except Exception:
            pass
        return ""


def room_facts(db, workspace_id: str, channel_target: str, agent_name: str,
               source: Optional[str], metadata: Optional[dict], direct: bool = False) -> Optional[dict]:
    """The room as data, for a bot reached through Erawan's own platform.

    Unlike the note, this carries addresses: it goes to Erawan's platform (the
    Pixel Bot gateway, Erawan OPS), never to a third party, so the bot's side
    can decide by who is really there — Erawan OPS answers only a room of
    operators. The asker is set only when the server stamped the sender.
    With ``direct``, a direct message is a room of two: the person and this
    bot, keyed by the DM's conversation id. None for anything else.
    """
    from app.models import WorkspaceMember

    me = db.get(WorkspaceMember, (str(workspace_id), agent_name))
    if direct and (channel_target or "") == f"openagents:{agent_name}":
        return _dm_facts(str(workspace_id), agent_name, me, source, metadata)
    channel = _channel(db, str(workspace_id), channel_target or "")
    if channel is None:
        return None
    asking_bot = (source or "")[len("openagents:"):] if (source or "").startswith("openagents:") else None
    return {
        "workspace": str(workspace_id),
        "room": channel.name,
        "requester_email": verified_sender(source, metadata),
        "requester_bot": asking_bot,
        "people": _room_people(db, str(workspace_id), channel, limit=None),
        "owner_email": _norm(me.owner_email) if me is not None else None,
        # Names as people see them, so the bot's side can show its owner which
        # room a conversation is and what the bot is called here (Pixel Bot's
        # page for the bot). Never used to decide anything.
        "room_title": _flat(channel.title or "") or channel.name,
        "agent_display": (_flat(me.display_name or "") if me is not None else "") or agent_name,
    }


def _dm_facts(workspace_id: str, agent_name: str, me, source: Optional[str],
              metadata: Optional[dict]) -> Optional[dict]:
    from app.business.direct_messages import dm_session_id

    person = verified_sender(source, metadata)
    if person is None:
        # Only a person the server vouches for makes a DM a room the bot's side can judge.
        return None
    display = (_flat(me.display_name or "") if me is not None else "") or agent_name
    return {
        "workspace": workspace_id,
        "room": dm_session_id(f"human:{person}", f"openagents:{agent_name}"),
        "requester_email": person,
        "requester_bot": None,
        "people": [person],
        "owner_email": _norm(me.owner_email) if me is not None else None,
        "room_title": f"Direct message with {display}",
        "agent_display": display,
    }


def safe_room_facts(db, workspace_id, channel_target, agent_name, source, metadata,
                    direct: bool = False) -> Optional[dict]:
    """room_facts, or None if it fails; the bot's side then refuses what it must."""
    import logging

    try:
        return room_facts(db, str(workspace_id), channel_target or "", agent_name, source, metadata, direct)
    except Exception as e:  # pragma: no cover - defensive
        logging.getLogger(__name__).warning("room_roster: no facts for %s: %s", agent_name, e)
        try:
            db.rollback()
        except Exception:
            pass
        return None
