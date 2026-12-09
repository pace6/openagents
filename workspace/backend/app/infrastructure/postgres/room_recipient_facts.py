"""Load the roster, collaborators and bounded event evidence for Room routing."""

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select

from app.business.room_recipient_selection import RoutingCollaboration, RoutingMember, RoutingPerson
from app.business.room_routing_context import HISTORY_MESSAGES
from app.config import config
from app.infrastructure.postgres.access_resources import channel_participant_emails
from app.infrastructure.postgres.conversations import _message
from app.models import WorkspaceCollaborator, WorkspaceMember
from app.services.event_store import (
    BeforeTime, Channel, ChatKind, EventMatch, EventStore, ExactTarget, Latest, Like, Order, Projection, Service,
)
from app.services.thread_collaboration import settings
from openagents.core.onm_events import WorkspaceEventTypes


@dataclass(frozen=True)
class StoredParticipant:
    agent_name: str


@dataclass(frozen=True)
class StoredRoutingRoom:
    id: str
    name: str
    participants: tuple[StoredParticipant, ...]
    master_agent: str | None
    response_mode: str | None
    orchestration_mode: str | None
    orchestration_instruction: str | None

    @classmethod
    def from_channel(cls, channel):
        return cls(channel.id, channel.name, tuple(StoredParticipant(p.agent_name) for p in (channel.participants or ())),
                   channel.master_agent, channel.response_mode, channel.orchestration_mode, channel.orchestration_instruction)


@dataclass(frozen=True)
class StoredCollaboration:
    settings: dict

    def for_agent(self, name):
        entry = self.settings.get(name)
        return RoutingCollaboration(entry.get("instructions"), entry.get("review_after")) if entry else None


class PostgresRoomRecipientFacts:
    def __init__(self, scope):
        self.scope = scope

    def members(self, names, *, active_only=False):
        db, workspace_id = self.scope()
        query = select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.agent_name.in_(names),
        )
        if active_only:
            query = query.where(WorkspaceMember.status != "removed")
        return tuple(RoutingMember(row.agent_name, row.display_name, row.role, row.description, row.status,
                                   row.agent_type, row.last_heartbeat) for row in db.scalars(query))

    def room_people(self, room):
        db, _ = self.scope()
        return channel_participant_emails(db, room)

    def people(self, emails):
        db, workspace_id = self.scope()
        rows = db.scalars(select(WorkspaceCollaborator).where(
            WorkspaceCollaborator.workspace_id == workspace_id, WorkspaceCollaborator.email.in_(emails),
        ))
        return tuple(RoutingPerson(row.email, row.display_name) for row in rows)

    def collaboration(self, room):
        if not config.THREAD_COLLABORATION_ENABLED:
            return StoredCollaboration({})
        db, workspace_id = self.scope()
        return StoredCollaboration(settings(db, workspace_id, room.name))

    def recent_turns(self, room, before):
        db, workspace_id = self.scope()
        rows = EventStore(db, workspace_id, Service()).read_messages(
            ExactTarget(f"channel/{room.name}"), BeforeTime(before.timestamp, HISTORY_MESSAGES),
            EventMatch(source=(Like("human:%"), Like("openagents:%")), chat=ChatKind.INCLUDING_MISSING,
                       exclude_id=before.id, unrecalled=True, exclude_routing=True),
        )
        return tuple(_message(row) for row in reversed(rows))

    def latest_human_routing(self, room):
        db, workspace_id = self.scope()
        return next(iter(EventStore(db, workspace_id, Service()).read_events(
            Channel(room.name), Latest(1, Order.NEWEST_BY_TIME),
            EventMatch(type=WorkspaceEventTypes.MESSAGE_POSTED, source=Like("human:%"),
                       chat=ChatKind.INCLUDING_MISSING_PG_TEXT),
            Projection.METADATA,
        )), {}) or {}

    def agent_timeout(self):
        return timedelta(seconds=config.AGENT_TIMEOUT_SECONDS)

    def routing_enabled(self):
        return config.ROUTER_LLM_ENABLED
