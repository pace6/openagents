"""Persist bridge rooms and receipts in the same session as Room staging."""

import asyncio
import logging
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.business.bridges import BridgeBinding, BridgePostRejected, PlatformBinding, SlackSender
from app.business.conversations import AppendedMessage, Message
from app.infrastructure.postgres.conversations import open_read_scope
from app.models import Channel, ChannelMember, IntegrationBinding, Workspace
from app.services import integrations as legacy
from app.services.event_delivery import invalidate_poll_cache, publish_message_feed
from openagents.core.onm_events import Event
from openagents.core.onm_mods import EventRejected

logger = logging.getLogger("app.services.integrations")


@dataclass
class _Ingest:
    db: Session
    scopes: ExitStack
    workspace: Workspace | None = None
    platform: str | None = None


_ingest: ContextVar[_Ingest] = ContextVar("bridge_ingest")


class PostgresBridgeWork:
    @contextmanager
    def session(self):
        db = legacy.SessionLocal()
        try:
            with ExitStack() as scopes:
                token = _ingest.set(_Ingest(db, scopes))
                try:
                    yield
                finally:
                    _ingest.reset(token)
        finally:
            db.close()


def _platform_binding(row):
    return PlatformBinding(str(row.id), row.platform, row.bot_token, dict(row.config or {}))


class PostgresBindings:
    def binding(self, binding_id):
        ingest = _ingest.get()
        row = ingest.db.get(IntegrationBinding, binding_id)
        if row is None or row.status != "active":
            return None
        workspace = ingest.db.get(Workspace, row.workspace_id)
        if workspace is None or workspace.status == "deleted":
            return None
        ingest.workspace = workspace
        ingest.platform = row.platform
        ingest.scopes.enter_context(open_read_scope(ingest.db, workspace.id))
        return BridgeBinding(str(row.id), row.platform, row.default_agent, (row.config or {}).get("domain", "feishu"))

    def for_room(self, workspace_id, room):
        resolved = legacy.resolve_binding_for_channel(workspace_id, room)
        if resolved is None:
            return None
        row, conversation = resolved
        return _platform_binding(row), conversation

    def record_result(self, binding_id, error):
        legacy._record_binding_result(binding_id, error)


class PostgresBridgeRooms:
    def room(self, name):
        ingest = _ingest.get()
        return ingest.db.execute(select(Channel).where(
            Channel.workspace_id == str(ingest.workspace.id), Channel.name == name,
        )).scalar_one_or_none() is not None

    def provision(self, name, title, master):
        ingest = _ingest.get()
        room = Channel(
            workspace_id=str(ingest.workspace.id), name=name, title=title,
            created_by=f"system:integration-{ingest.platform}", master_agent=master, status="active",
        )
        ingest.db.add(room)
        ingest.db.flush()
        if master:
            # Room routing reads this relationship when it stages the post.
            room.participants.append(ChannelMember(agent_name=master))
            ingest.db.flush()


class PostgresBridgePosts:
    def __init__(self, stage_message):
        self.stage_message = stage_message

    def stage(self, post):
        ingest = _ingest.get()
        workspace = ingest.workspace
        event = Event(
            type="workspace.message.posted", source=post.source, target=f"channel/{post.room}",
            payload={"content": post.text, "message_type": "chat"},
            metadata={"integration": post.integration}, visibility="channel", network=str(workspace.id),
        )
        notices = []
        try:
            asyncio.run(self.stage_message(event, workspace, ingest.db, token=workspace.password_hash,
                                           notices=notices))
        except EventRejected as exc:
            raise BridgePostRejected(exc.reason) from exc
        return AppendedMessage(Message(
            event.id, event.network, event.type, event.source, event.target, event.timestamp,
            event.payload, event.metadata, event.visibility,
        ), tuple(notices))


class IngestBridgeEffects:
    def __init__(self, invoke_hosted, advance_workflow):
        self.invoke_hosted = invoke_hosted
        self.advance_workflow = advance_workflow

    def after_post(self, posted):
        event = posted.message
        workspace = _ingest.get().workspace
        snapshot = {
            "id": event.id, "type": event.type, "source": event.source, "target": event.target,
            "payload": event.payload, "metadata": event.metadata, "timestamp": event.timestamp,
        }
        try:
            invalidate_poll_cache(str(workspace.id), event.type)
        except Exception:
            pass
        try:
            publish_message_feed(str(workspace.id), snapshot, posted.notices)
        except Exception:
            pass
        try:
            asyncio.run(self.invoke_hosted(str(workspace.id), snapshot))
        except Exception:
            logger.exception("integrations: cloud agent invoke failed")
        try:
            self.advance_workflow(str(workspace.id), snapshot)
        except Exception:
            logger.exception("integrations: workflow advance failed")


class BridgePlatformClients:
    def display_name(self, binding_id, sender):
        if isinstance(sender, SlackSender):
            return legacy.slack_user_display_name(sender.bot_token, sender.user_id)
        db = legacy.SessionLocal()
        try:
            row = db.get(IntegrationBinding, binding_id)
        finally:
            db.close()
        if row is None:
            return None
        if sender.open_id == "unknown":
            return "user"
        return legacy.lark_user_display_name(_platform_binding(row), sender.open_id)

    def send(self, binding, conversation, sender, text, *, is_agent):
        chat_id, root = conversation
        if binding.platform == "telegram":
            legacy._send_telegram(binding.bot_token, chat_id, sender, text)
        elif binding.platform == "slack":
            legacy._send_slack(binding.bot_token, chat_id, sender, text, is_agent=is_agent, thread_ts=root)
        elif binding.platform == "lark":
            legacy._send_lark(binding, chat_id, sender, text, root_message_id=root)
