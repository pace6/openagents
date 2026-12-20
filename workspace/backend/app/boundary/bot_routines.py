"""Resolve the callers of bot routines (a signed-in member, or a paired bot by its own token) and translate
links, routines and runs for the wire. The bot's token opens these routes only: it is no Workspace credential.
"""

from contextlib import contextmanager
from datetime import timezone
from typing import Callable

from app.access import resolve_current_user
from app.business.bot_routines import (
    BotLink, BotNotice, BotNoticeSent, BotRoutine, BotRoutinePort, BotRoutineRejected, BotRun, BotSelf, BotSource, Member, Redeemed, RoomName,
    SourceBot, TeamBot, dm_person,
)
from app.response import json_response
from app.services.workspace_directory import resolve_workspace


_make_operations: Callable[[object], BotRoutinePort]
_role_of: Callable[[object, object, str], str | None]

ADMIN_ROLES = ("admin", "owner")
MEMBER_ROLES = ("member", "admin", "owner")


def bind_bot_routines(make_operations, role_of) -> None:
    """make_operations(db) gives the operations on the request's session; role_of(db, workspace, email) the
    person's role in the Workspace."""
    global _make_operations, _role_of
    _make_operations, _role_of = make_operations, role_of


@contextmanager
def _session(db, commit: bool):
    try:
        yield
    except BotRoutineRejected as exc:
        db.commit() if exc.keep else db.rollback()
        raise
    except BaseException:
        db.rollback()
        raise
    if commit:
        db.commit()


@contextmanager
def member_request(db, network, authorization, commit: bool = False):
    workspace = resolve_workspace(db, network) if network else None
    if workspace is None or getattr(workspace, "deleted_at", None) is not None:
        raise BotRoutineRejected(404, "no such workspace")
    user = resolve_current_user(db, authorization)
    if user is None or not user.email:
        raise BotRoutineRejected(401, "sign in first")
    role = _role_of(db, workspace, user.email)
    if role not in MEMBER_ROLES:
        raise BotRoutineRejected(403, "only members of this workspace may do this")
    with _session(db, commit):
        yield _make_operations(db), Member(str(workspace.id), user.email.strip().lower(), role in ADMIN_ROLES)


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    return value.strip() if scheme.lower() == "bearer" else None


@contextmanager
def bot_request(db, authorization, commit: bool = False, redeeming: bool = False):
    operations = _make_operations(db)
    with _session(db, commit or redeeming):
        yield operations, (None if redeeming else operations.bot(_bearer(authorization)))


def bot_refusal(exc: BotRoutineRejected):
    data = {"error": exc.code} if exc.code else None
    if data is not None and exc.agent_name:
        data["agent_name"] = exc.agent_name
    return json_response(exc.status, str(exc), data)


def _iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _room(room: RoomName | None):
    return {"name": room.name, "title": room.title} if room else None


def _link(link: BotLink):
    return {"agentName": link.agent_name, "displayName": link.display_name, "ownerEmail": link.owner_email,
            "firstRoom": link.first_room, "connectedAt": _iso(link.created_at), "revokedAt": _iso(link.revoked_at),
            "connected": link.revoked_at is None}


def routine_payload(routine: BotRoutine):
    """A routine as the team sees it."""
    return {"agentName": routine.agent_name, "key": routine.key, "name": routine.name, "what": routine.what,
            "schedule": {"cron": routine.cron, "timezone": routine.timezone}, "nextAt": _iso(routine.next_at),
            "enabled": routine.enabled, "taken": routine.taken,
            # A routine reports to a room, or to one person's direct message with the bot (dmOf).
            "room": None if dm_person(routine.room) else routine.room, "dmOf": dm_person(routine.room),
            "decidedAt": _iso(routine.decided_at), "pending": routine.decided_at is None}


def bot_payload(routine: BotRoutine):
    """A routine as the bot that declared it sees it: what the team chose."""
    return {"key": routine.key, "name": routine.name, "taken": routine.taken,
            "room": routine.room if routine.taken and not dm_person(routine.room) else None,
            "direct": bool(routine.taken and dm_person(routine.room)), "decided": routine.decided_at is not None}


def run_payload(run: BotRun):
    return {"id": run.id, "routine": run.routine_key, "runId": run.run_id, "dueAt": _iso(run.due_at),
            "startedAt": _iso(run.started_at), "finishedAt": _iso(run.finished_at), "status": run.status,
            "summary": run.summary, "messageId": run.message_id}


def notice_payload(notice: BotNotice):
    """A notice as the team sees it: new (pending) until somebody chose for it, though it is delivered already."""
    return {"agentName": notice.agent_name, "key": notice.key, "name": notice.name, "what": notice.what,
            "loud": notice.loud, "taken": notice.taken,
            "room": None if dm_person(notice.room) else notice.room, "dmOf": dm_person(notice.room),
            "decidedAt": _iso(notice.decided_at), "pending": notice.decided_at is None}


def notice_bot_payload(notice: BotNotice):
    """A notice as the bot that declared it sees it: whether it is taken and where it goes."""
    return {"key": notice.key, "name": notice.name, "loud": notice.loud, "taken": notice.taken,
            "room": notice.room if notice.taken and not dm_person(notice.room) else None,
            "direct": bool(notice.taken and dm_person(notice.room)), "decided": notice.decided_at is not None}


def sent_payload(sent: BotNoticeSent):
    return {"id": sent.id, "ref": sent.ref, "summary": sent.summary, "sentAt": _iso(sent.sent_at),
            "messageId": sent.message_id}


def team_bot_payload(bot: TeamBot):
    return {**_link(bot.link), "routines": [
        {**routine_payload(routine), "lastRun": run_payload(run) if run else None} for routine, run in bot.routines
    ], "notices": [
        {**notice_payload(notice), "lastSent": sent_payload(sent) if sent else None} for notice, sent in bot.notices
    ]}


def self_payload(found: BotSelf):
    return {"agentName": found.link.agent_name, "displayName": found.link.display_name,
            "workspace": found.link.workspace, "rooms": [_room(r) for r in found.rooms],
            "routines": [bot_payload(r) for r in found.routines],
            "notices": [notice_bot_payload(n) for n in found.notices]}


def redeemed_payload(db, done: Redeemed):
    workspace = resolve_workspace(db, done.link.workspace)
    return {"token": done.token, "agentName": done.link.agent_name, "displayName": done.link.display_name,
            "workspace": {"id": done.link.workspace, "name": getattr(workspace, "name", None)},
            "room": _room(done.room)}


def source_payload(source: BotSource):
    """A bot source as the team sees it; its root and key stay on the server."""
    return {"id": source.id, "name": source.name, "connectedBy": source.created_by,
            "connectedAt": _iso(source.created_at)}


def source_redeemed_payload(db, source: BotSource):
    """What the source learns on redeeming: itself, and the workspace by id and name."""
    workspace = resolve_workspace(db, source.workspace)
    return {"source": source_payload(source),
            "workspace": {"id": source.workspace, "name": getattr(workspace, "name", None)}}


def source_bot_payload(bot: SourceBot):
    return {"agentName": bot.agent_name, "displayName": bot.display_name, "what": bot.what, "runs": bot.runs,
            "online": bot.online, "answers": bot.answers}
