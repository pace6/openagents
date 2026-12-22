"""Bot routine storage in the request's session (business/bot_routines.py)."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, select

from app.business.bot_routines import (
    BotLink, BotNotice, BotNoticeSent, BotRoutine, BotRun, BotSource, PairingCode, RoomName, dm_person,
)
from app.business.conversations import Message
from app.business.direct_messages import NO_RESPONSE
from app.business.room_messages import RoomAddress, RoomPostMessage, RoutingAssignment
from app.infrastructure.postgres.access_resources import workspace_human_role
from app.models import (
    BotLinkRecord, BotNoticeRecord, BotNoticeSentRecord, BotPairingCodeRecord, BotRoutineRecord, BotRoutineRunRecord, BotSourceRecord, Channel,
    ChannelMember,
    CloudAgentConfig, EventRecord, Workspace, WorkspaceMember,
)
from openagents.core.onm_events import Event


BOT_AGENT_TYPE = "bot:linked"
# The answer keys a paired bot may bring, by prefix: the hosted provider the Workspace then calls it through
# (services/changbot_agent.py, ERAWANOPS_PROVIDER), and the member's description, as when the key is pasted
# into its card (routers/cloud_agents.py).
ANSWER_PROVIDERS = {"eops_": ("erawanops", "Erawan agent (answers a room of Erawan operators)")}


def _aware(at):
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def answer_provider(key):
    return next((found for prefix, found in ANSWER_PROVIDERS.items() if key.startswith(prefix)), None)
MEMBER_ROLES = ("member", "admin", "owner")


def _code(row):
    return PairingCode(row.code, str(row.workspace_id), row.created_by, row.expires_at, row.room,
                       row.reconnect_agent, row.redeemed_at, row.agent_name, row.purpose)


def _source(row):
    return BotSource(row.id, str(row.workspace_id), row.name, row.root_url, row.created_by, row.created_at,
                     row.revoked_at)


def _link(row):
    return BotLink(str(row.workspace_id), row.agent_name, row.owner_email, row.display_name, row.first_room,
                   row.created_at, row.revoked_at)


def _routine(row):
    return BotRoutine(str(row.workspace_id), row.agent_name, row.key, row.name, row.what, row.cron, row.timezone,
                      row.next_at, row.enabled, row.taken, row.decided_at, row.room, row.retired_at)


def _notice(row):
    return BotNotice(str(row.workspace_id), row.agent_name, row.key, row.name, row.what, row.loud, row.taken, row.room,
                     row.decided_at, row.retired_at)


def _sent(row):
    return BotNoticeSent(row.id, str(row.workspace_id), row.agent_name, row.notice_key, row.ref, row.summary,
                         row.message_id, row.sent_at)


def _run(row):
    return BotRun(row.id, str(row.workspace_id), row.agent_name, row.routine_key, row.run_id, row.due_at,
                  row.status, row.summary, row.started_at, row.finished_at, row.message_id)


class PostgresBotRoutineStore:
    def __init__(self, db):
        self.db = db

    def add_code(self, code):
        self.db.add(BotPairingCodeRecord(code=code.code, workspace_id=code.workspace, created_by=code.created_by,
                                         room=code.room, reconnect_agent=code.reconnect_agent,
                                         expires_at=code.expires_at, purpose=code.purpose))
        self.db.flush()

    def code(self, code, lock=False):
        query = select(BotPairingCodeRecord).where(BotPairingCodeRecord.code == code)
        row = self.db.execute(query.with_for_update() if lock else query).scalar_one_or_none()
        return _code(row) if row else None

    def redeem_code(self, code, agent_name, at):
        row = self.db.get(BotPairingCodeRecord, code)
        row.redeemed_at, row.agent_name = at, agent_name
        self.db.flush()

    def _link_row(self, workspace, agent_name):
        return self.db.get(BotLinkRecord, (workspace, agent_name))

    def link(self, workspace, agent_name):
        row = self._link_row(workspace, agent_name)
        return _link(row) if row else None

    def link_by_token(self, token_hash):
        row = self.db.execute(select(BotLinkRecord).where(BotLinkRecord.token_hash == token_hash)).scalar_one_or_none()
        return _link(row) if row else None

    def links(self, workspace):
        rows = self.db.execute(select(BotLinkRecord).where(BotLinkRecord.workspace_id == workspace)
                               .order_by(BotLinkRecord.created_at)).scalars()
        return [_link(r) for r in rows]

    def save_link(self, link, token_hash):
        row = self._link_row(link.workspace, link.agent_name)
        if row is None:
            row = BotLinkRecord(workspace_id=link.workspace, agent_name=link.agent_name)
            self.db.add(row)
        row.token_hash, row.owner_email, row.display_name = token_hash, link.owner_email, link.display_name
        row.first_room, row.revoked_at = link.first_room, None
        if link.created_at is not None:
            row.created_at = link.created_at
        self.db.flush()

    def revoke_link(self, workspace, agent_name, at):
        row = self._link_row(workspace, agent_name)
        if row is not None:
            row.revoked_at = at
            self.db.flush()

    def add_source(self, source, key):
        for row in self.db.execute(select(BotSourceRecord).where(
            BotSourceRecord.workspace_id == source.workspace, BotSourceRecord.root_url == source.root_url,
            BotSourceRecord.revoked_at.is_(None),
        )).scalars():
            row.revoked_at = source.created_at
        self.db.add(BotSourceRecord(id=source.id, workspace_id=source.workspace, name=source.name,
                                    root_url=source.root_url, api_key=key, created_by=source.created_by,
                                    created_at=source.created_at))
        self.db.flush()

    def _source_row(self, workspace, source_id):
        row = self.db.get(BotSourceRecord, source_id)
        if row is None or str(row.workspace_id) != str(workspace) or row.revoked_at is not None:
            return None
        return row

    def source(self, workspace, source_id):
        row = self._source_row(workspace, source_id)
        return None if row is None else (_source(row), row.api_key)

    def sources(self, workspace):
        return [_source(row) for row in self.db.execute(select(BotSourceRecord).where(
            BotSourceRecord.workspace_id == workspace, BotSourceRecord.revoked_at.is_(None),
        ).order_by(BotSourceRecord.created_at)).scalars()]

    def revoke_source(self, workspace, source_id, at):
        row = self._source_row(workspace, source_id)
        if row is not None:
            row.revoked_at = at
            self.db.flush()

    def _routine_query(self, workspace, agent_name):
        query = select(BotRoutineRecord).where(BotRoutineRecord.workspace_id == workspace)
        if agent_name is not None:
            query = query.where(BotRoutineRecord.agent_name == agent_name)
        return query.order_by(BotRoutineRecord.agent_name, BotRoutineRecord.next_at.asc().nulls_last(),
                              BotRoutineRecord.key)

    def routines(self, workspace, agent_name=None):
        query = self._routine_query(workspace, agent_name).where(BotRoutineRecord.retired_at.is_(None))
        return [_routine(r) for r in self.db.execute(query).scalars()]

    def all_routines(self, workspace, agent_name):
        return [_routine(r) for r in self.db.execute(self._routine_query(workspace, agent_name)).scalars()]

    def save_routine(self, routine):
        row = self.db.get(BotRoutineRecord, (routine.workspace, routine.agent_name, routine.key))
        if row is None:
            row = BotRoutineRecord(workspace_id=routine.workspace, agent_name=routine.agent_name, key=routine.key)
            self.db.add(row)
        row.name, row.what, row.cron, row.timezone = routine.name, routine.what, routine.cron, routine.timezone
        row.next_at, row.enabled, row.taken = routine.next_at, routine.enabled, routine.taken
        row.decided_at, row.room, row.retired_at = routine.decided_at, routine.room, routine.retired_at
        self.db.flush()

    def run(self, workspace, agent_name, run_id):
        row = self.db.execute(select(BotRoutineRunRecord).where(
            BotRoutineRunRecord.workspace_id == workspace, BotRoutineRunRecord.agent_name == agent_name,
            BotRoutineRunRecord.run_id == run_id,
        )).scalar_one_or_none()
        return _run(row) if row else None

    def save_run(self, run):
        row = self.db.get(BotRoutineRunRecord, run.id)
        if row is None:
            row = BotRoutineRunRecord(id=run.id, workspace_id=run.workspace, agent_name=run.agent_name,
                                      routine_key=run.routine_key, run_id=run.run_id)
            self.db.add(row)
        row.due_at, row.started_at, row.finished_at = run.due_at, run.started_at, run.finished_at
        row.status, row.summary, row.message_id = run.status, run.summary, run.message_id
        self.db.flush()

    def _runs_query(self, workspace, agent_name, key):
        return select(BotRoutineRunRecord).where(
            BotRoutineRunRecord.workspace_id == workspace, BotRoutineRunRecord.agent_name == agent_name,
            BotRoutineRunRecord.routine_key == key,
        ).order_by(BotRoutineRunRecord.due_at.desc(), BotRoutineRunRecord.created_at.desc())

    def runs(self, workspace, agent_name, key, limit):
        return [_run(r) for r in self.db.execute(self._runs_query(workspace, agent_name, key).limit(limit)).scalars()]

    def trim_runs(self, workspace, agent_name, key, keep):
        old = [r.id for r in self.db.execute(self._runs_query(workspace, agent_name, key).offset(keep)).scalars()]
        if old:
            self.db.execute(delete(BotRoutineRunRecord).where(BotRoutineRunRecord.id.in_(old)))
            self.db.flush()


    def _notice_query(self, workspace, agent_name):
        query = select(BotNoticeRecord).where(BotNoticeRecord.workspace_id == workspace)
        if agent_name is not None:
            query = query.where(BotNoticeRecord.agent_name == agent_name)
        return query.order_by(BotNoticeRecord.agent_name, BotNoticeRecord.position, BotNoticeRecord.key)

    def notices(self, workspace, agent_name=None):
        query = self._notice_query(workspace, agent_name).where(BotNoticeRecord.retired_at.is_(None))
        return [_notice(r) for r in self.db.execute(query).scalars()]

    def all_notices(self, workspace, agent_name):
        return [_notice(r) for r in self.db.execute(self._notice_query(workspace, agent_name)).scalars()]

    def save_notice(self, notice, position=None):
        row = self.db.get(BotNoticeRecord, (notice.workspace, notice.agent_name, notice.key))
        if row is None:
            row = BotNoticeRecord(workspace_id=notice.workspace, agent_name=notice.agent_name, key=notice.key)
            self.db.add(row)
        row.name, row.what, row.loud, row.taken = notice.name, notice.what, notice.loud, notice.taken
        row.room, row.decided_at, row.retired_at = notice.room, notice.decided_at, notice.retired_at
        if position is not None:
            row.position = position
        self.db.flush()

    def _sent_query(self, workspace, agent_name, key):
        return select(BotNoticeSentRecord).where(
            BotNoticeSentRecord.workspace_id == workspace, BotNoticeSentRecord.agent_name == agent_name,
            BotNoticeSentRecord.notice_key == key,
        ).order_by(BotNoticeSentRecord.sent_at.desc(), BotNoticeSentRecord.id.desc())

    def sent(self, workspace, agent_name, key, limit):
        return [_sent(r) for r in self.db.execute(self._sent_query(workspace, agent_name, key).limit(limit)).scalars()]

    def sent_by_ref(self, workspace, agent_name, ref):
        row = self.db.execute(select(BotNoticeSentRecord).where(
            BotNoticeSentRecord.workspace_id == workspace, BotNoticeSentRecord.agent_name == agent_name,
            BotNoticeSentRecord.ref == ref,
        )).scalar_one_or_none()
        return _sent(row) if row else None

    def add_sent(self, sent, keep):
        self.db.add(BotNoticeSentRecord(id=sent.id, workspace_id=sent.workspace, agent_name=sent.agent_name,
                                        notice_key=sent.notice_key, ref=sent.ref, summary=sent.summary,
                                        message_id=sent.message_id, sent_at=sent.sent_at))
        self.db.flush()
        old = [r.id for r in self.db.execute(
            self._sent_query(sent.workspace, sent.agent_name, sent.notice_key).offset(keep)).scalars()]
        if old:
            self.db.execute(delete(BotNoticeSentRecord).where(BotNoticeSentRecord.id.in_(old)))
            self.db.flush()


class PostgresBotWorkspace:
    """The Workspace's agents, rooms and people, as a paired bot meets them."""

    def __init__(self, db):
        self.db = db

    def _room_row(self, workspace, room):
        return self.db.execute(select(Channel).where(
            Channel.workspace_id == workspace, Channel.name == room,
            Channel.status.notin_(("archived", "deleted")),
        )).scalars().first()

    def room(self, workspace, room):
        row = self._room_row(workspace, room)
        return RoomName(row.name, row.title or row.name) if row else None

    def agent_taken(self, workspace, agent_name):
        member = self.db.get(WorkspaceMember, (workspace, agent_name))
        return member is not None and member.status != "removed"

    def agent_owner(self, workspace, agent_name):
        member = self.db.get(WorkspaceMember, (workspace, agent_name))
        return None if member is None else (member.owner_email or "").strip().lower()

    def joined_after(self, workspace, agent_name, at):
        member = self.db.get(WorkspaceMember, (workspace, agent_name))
        joined = member.joined_at if member is not None else None
        return joined is not None and _aware(joined) > _aware(at)

    def add_bot(self, workspace, agent_name, display_name, owner_email, *, anew_at=None):
        member = self.db.get(WorkspaceMember, (workspace, agent_name))
        if member is None:
            self.db.add(WorkspaceMember(workspace_id=workspace, agent_name=agent_name, display_name=display_name,
                                        owner_email=owner_email, role="member", agent_type=BOT_AGENT_TYPE,
                                        status="online"))
        elif member.status == "removed":
            # An agent somebody removed: the name is free again, and the pairing makes it anew.
            member.display_name, member.owner_email = display_name, owner_email
            member.agent_type, member.status, member.last_heartbeat = BOT_AGENT_TYPE, "online", None
            member.joined_at = datetime.now(timezone.utc)
        else:
            # A bot reconnecting (Erawan OPS was a cloud agent before) keeps its kind and settings.
            member.display_name = display_name
            if anew_at is not None:
                member.joined_at = anew_at
        self.db.flush()

    def set_online(self, workspace, agent_name, online):
        member = self.db.get(WorkspaceMember, (workspace, agent_name))
        if member is not None and member.status != "removed":
            member.status = "online" if online else "offline"
            self.db.flush()

    def set_answering(self, workspace, agent_name, key, active):
        config = self.db.execute(select(CloudAgentConfig).where(
            CloudAgentConfig.workspace_id == workspace, CloudAgentConfig.agent_name == agent_name,
        )).scalar_one_or_none()
        if key:
            provider, description = answer_provider(key)
            if config is None:
                config = CloudAgentConfig(workspace_id=workspace, agent_name=agent_name, provider=provider,
                                          model=provider, category="chat", api_key=key)
                self.db.add(config)
            config.provider, config.model, config.category, config.api_key = provider, provider, "chat", key
            config.base_url = config.system_prompt = config.max_tokens = None
            member = self.db.get(WorkspaceMember, (workspace, agent_name))
            member.agent_type, member.description = f"cloud:{provider}", description
        elif config is None:
            return
        config.status = "active" if active else "disabled"
        self.db.flush()

    def join_room(self, workspace, agent_name, room):
        row = self._room_row(workspace, room)
        if row is None:
            return
        if self.db.get(ChannelMember, (row.id, agent_name)) is None:
            self.db.add(ChannelMember(channel_id=row.id, agent_name=agent_name))
            self.db.flush()

    def bot_rooms(self, workspace, agent_name):
        rows = self.db.execute(
            select(Channel.name, Channel.title)
            .join(ChannelMember, ChannelMember.channel_id == Channel.id)
            .where(Channel.workspace_id == workspace, ChannelMember.agent_name == agent_name,
                   Channel.status.notin_(("archived", "deleted")))
            .order_by(Channel.name)
        ).all()
        return [RoomName(name, title or name) for name, title in rows]

    def is_member(self, workspace, email):
        row = self.db.get(Workspace, workspace)
        return row is not None and workspace_human_role(self.db, row, email) in MEMBER_ROLES

    def role(self, workspace, email):
        return workspace_human_role(self.db, workspace, email)


class PostgresBotReportPoster:
    """Post a run's message in its room as the bot, addressed to nobody, in its own unit of work so it reaches
    people live and in their notifications like any bot message."""

    def __init__(self, db, rooms, open_room_scope, work, direct=None, open_direct_scope=None):
        self.db = db
        self.rooms = rooms
        self.open_room_scope = open_room_scope
        self.work = work
        # A routine that reports to a person's direct message with the bot posts there (idea/routine-dm.html).
        self.direct = direct
        self.open_direct_scope = open_direct_scope

    async def post(self, workspace, agent_name, room, text, run_id):
        message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"pixelteam:bot-run:{workspace}:{agent_name}:{run_id}"))
        if self.db.get(EventRecord, message_id) is not None:
            return message_id
        person = dm_person(room)
        if person is not None:
            return await self._post_direct(workspace, agent_name, person, text, run_id, message_id)
        row = self.db.get(Workspace, workspace)
        event = Event(id=message_id, type="workspace.message.posted", source=f"openagents:{agent_name}",
                      target=f"channel/{room}", payload={"content": text, "message_type": "chat"},
                      metadata={"bot_routine_run": run_id})
        message = RoomPostMessage(event.id, workspace, event.type, event.source, RoomAddress(event.target),
                                  event.timestamp, event.payload, event.metadata, event.visibility)
        with self.open_room_scope(self.db, workspace, token=row.password_hash, bearer=None, collect_notices=False):
            self.work.open()
            try:
                await self.rooms.stage_message(message, RoutingAssignment((NO_RESPONSE,)))
                self.work.write()
                self.work.commit()
            except Exception:
                self.work.rollback()
                raise
        return message_id

    async def _post_direct(self, workspace, agent_name, person, text, run_id, message_id):
        if self.direct is None:
            raise RuntimeError("this Workspace posts no routine report in a direct message")
        event = Event(id=message_id, type="workspace.message.posted", source=f"openagents:{agent_name}",
                      target=f"human:{person}", payload={"content": text, "message_type": "chat"},
                      metadata={"bot_routine_run": run_id, "target_agents": [NO_RESPONSE]}, visibility="direct")
        message = Message(event.id, workspace, event.type, event.source, event.target, event.timestamp,
                          event.payload, event.metadata, event.visibility)
        with self.open_direct_scope(self.db, workspace):
            await self.direct.send_message(message)
        return message_id
