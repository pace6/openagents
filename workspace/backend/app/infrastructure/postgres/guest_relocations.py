"""Persist a shared conversation's destination and launcher handovers."""

import copy
import hashlib
import secrets

from sqlalchemy import select

from app.access import _role_for_email, resolve_workspace
from app.business.guest_relocation import MoveAgent, MoveDestination, MoveWorkspace, Relocation, RelocationState
from app.infrastructure.postgres.conversations import _message, _scope_state, open_read_scope
from app.models import Channel, ChannelHumanMember, ChannelMember, Node, Workspace, WorkspaceMember
from app.services.event_store import Channel as EventChannel, EventStore, Order, Service, Whole
from app.services.guest_identity import is_guest_email
from app.services.guest_request_rows import links_for


def _db():
    return _scope_state.get().store.db


class PostgresGuestRelocationHistory:
    def __init__(self, messages):
        self.messages = messages

    def append_history(self, message):
        # The original is read in the source scope, but the copy belongs to the target.
        with open_read_scope(_db(), message.network_id):
            self.messages.append_history(message)


class PostgresGuestRelocations:
    def target(self, reference):
        workspace = resolve_workspace(_db(), reference)
        if workspace is None:
            return None
        return MoveWorkspace(str(workspace.id), workspace.slug, workspace.name, workspace.status == "deleted")

    def role(self, target, mover):
        db = _db()
        return _role_for_email(db, db.get(Workspace, target), mover)

    def roster(self, room):
        db = _db()
        channel = db.get(Channel, room.id)
        members = db.execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == room.workspace, WorkspaceMember.status != "removed",
        )).scalars().all()
        names = {participant.agent_name for participant in (channel.participants or ())}
        return [
            MoveAgent(member.agent_name, member.display_name, member.agent_type, tuple(member.capabilities or ()),
                      member.session_id, is_guest_email(member.owner_email))
            for member in members if member.agent_name in names
        ]

    def name_taken(self, target, agent):
        member = _db().get(WorkspaceMember, (target, agent))
        return member is not None and member.status != "removed"

    def stage_destination(self, room, target, agents):
        db = _db()
        channel = Channel(
            workspace_id=target.id, name=f"share-{secrets.token_hex(6)}", title=room.title, created_by=room.owner,
            master_agent=room.master_agent, response_mode=room.response_mode, visibility=room.visibility,
            owner_email=room.owner,
            status="active", last_event_at=room.last_event_at,
        )
        db.add(channel)
        db.flush()
        db.add(ChannelHumanMember(channel_id=channel.id, user_email=room.owner))

        relocations = []
        for agent in agents:
            db.add(WorkspaceMember(
                workspace_id=target.id, agent_name=agent.name, display_name=agent.display_name,
                owner_email=room.owner, role="member", agent_type=agent.type, status="offline",
            ))
            db.add(ChannelMember(channel_id=channel.id, agent_name=agent.name))
            node = Node(workspace_id=target.id, node_key=f"share-relocate-{secrets.token_hex(8)}",
                        owner_email=room.owner, name=f"{agent.display_name or agent.name} (shared)",
                        token=secrets.token_urlsafe(32))
            db.add(node)
            db.flush()
            relocations.append(Relocation(secrets.token_urlsafe(16), agent.name, str(node.id), agent.session_id))
        return MoveDestination(target, channel.name, channel.title, tuple(relocations))

    def source_history(self, room):
        source = EventStore(_db(), room.workspace, Service())
        rows = source.read_messages(EventChannel(room.name), Whole(Order.OLDEST))
        return [_message(row) for row in rows]

    def move_links(self, room, destination):
        for link in links_for(_db(), room.workspace, room.name):
            link.workspace_id = destination.workspace.id
            link.channel_name = destination.name

    def record_move(self, source, destination):
        workspace = _db().get(Workspace, source)
        settings = dict(workspace.settings or {})
        share = dict(settings.get("openagents_share") or {})
        share["moved_to"] = {
            "slug": destination.workspace.slug, "channel": destination.name, "workspaceId": destination.workspace.id,
        }
        share["relocations"] = [
            {"id": item.id, "agent": item.agent, "node_id": item.node_id, "session_id": item.session_id}
            for item in destination.relocations
        ]
        settings["openagents_share"] = share
        workspace.settings = settings

    def relocation_state(self, source):
        workspace = _db().get(Workspace, source)
        share = (workspace.settings or {}).get("openagents_share") or {}
        relocations = tuple(
            Relocation(row.get("id"), row.get("agent"), row.get("node_id"), row.get("session_id"),
                       bool(row.get("accepted")))
            for row in (share.get("relocations") or ())
        )
        moved = share.get("moved_to") or {}
        return RelocationState(moved.get("workspaceId"), moved.get("slug"), relocations)

    def node_token(self, node):
        row = _db().get(Node, node)
        if row is None:
            return None
        return lambda: row.token

    def save_accept(self, source, relocation, retire):
        workspace = _db().get(Workspace, source)
        settings = copy.deepcopy(workspace.settings or {})
        share = settings["openagents_share"]
        row = next(row for row in share["relocations"]
                   if row.get("id") == relocation.id and row.get("agent") == relocation.agent)
        row["accepted"] = True
        if retire:
            share["retired_token_hash"] = hashlib.sha256(f"owner:{workspace.password_hash}".encode("utf-8")).hexdigest()
            workspace.status = "deleted"
            workspace.password_hash = secrets.token_urlsafe(32)
        workspace.settings = settings
