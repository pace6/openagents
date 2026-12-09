"""Create rooms and change their owners and agent memberships."""

from collections.abc import Collection
from contextlib import contextmanager
from dataclasses import replace

from app.business.access import Principal
from app.business.conversations import UnitOfWork
from app.business.message_identity import human_sender_email
from app.business.room_names import PERSONAL_ONLY, is_assistant_room, normalize_visibility
from app.business.rooms import (
    Grants, RoomAccess, RoomCreation, RoomDraft, RoomLifecycleEvent, Rooms, RoomTransferStatus, WorkspaceCollaborators,
)
from app.business.shared_facts import Access, Agents

NO_AGENT = "__no_response__"
ROUTINE_LOCKED = "routine_channel_locked: membership of routines:* is managed by the system"


class RoomLifecycleRejected(Exception):
    pass


class RoomTransferAuditFailed(Exception):
    """The ownership change was staged before attempting its audit event."""


def can_manage_room(email: str | None, owner_email: str | None, *, is_admin: bool,
                    people: Collection[str]) -> bool:
    return bool(email and (email == owner_email or (is_admin and email in people)))


class RoomLifecycle:
    def __init__(self, work: UnitOfWork, rooms: Rooms, room_access: RoomAccess, grants: Grants,
                 collaborators: WorkspaceCollaborators, agents: Agents, access: Access):
        self.work = work
        self.rooms = rooms
        self.room_access = room_access
        self.agents = agents
        self.access = access
        self.grants = grants
        self.collaborators = collaborators

    @contextmanager
    def _transaction(self):
        self.work.open()
        try:
            yield
        except Exception:
            self.work.rollback()
            raise

    def check_room_create(self, person: Principal, request: RoomCreation) -> RoomCreation:
        """Bind a signed creator and check direct rights before staging a room."""
        email = person.email
        assert email is not None
        names = list(request.get("participants") or [])
        if master := request.get("master"):
            names.append(master)
        for name in names:
            agent = self.agents.agent(name)
            if agent is None or agent.status == "removed" or not self.access.can_use_agent(
                person, agent, room_sharing=False,
            ):
                raise RoomLifecycleRejected("You do not have direct access to this agent")
        return {**request, "creator_email": email, "owner_email": email}

    def create_room(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent:
        with self._transaction():
            saved = self.stage_create_room(change)
            self._commit_event(saved)
            return saved

    def stage_create_room(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent:
        payload = change.payload or {}
        if is_assistant_room(payload.get("name")):
            raise RoomLifecycleRejected("reserved_channel_forbidden")
        requested = set(payload.get("participants") or []) | {payload.get("master")}
        if "yumi" in requested and self.agents.builtin_assistant():
            raise RoomLifecycleRejected(PERSONAL_ONLY)

        creator = human_sender_email(payload, change.metadata) or (
            (payload.get("creator_email") or "").strip().lower() or None
        )
        human_source = change.source.startswith("human:")
        human_creator = bool(creator) and human_source
        visibility = normalize_visibility(payload.get("visibility")) or ("private" if human_creator else "public")
        owner = (payload.get("owner_email") or "").strip().lower() or None
        if owner and "@" not in owner:
            owner = None
        if owner is None and human_creator:
            owner = creator
        director = (payload.get("director_email") or "").strip().lower() or (creator if human_source else None)
        self._check_resume(payload, human_source, creator)
        room = self.rooms.create(RoomDraft(
            name=payload.get("name", f"channel-{change.id[:8]}"),
            title=payload.get("title"),
            title_manually_set=bool(payload.get("title")) and payload.get("title_manually_set") is True,
            created_by=change.source,
            master_agent=payload.get("master"),
            resume_from=payload.get("resume_from"),
            visibility=visibility,
            owner_email=owner,
            participants_can_invite=payload.get("participants_can_invite") is True,
            director_email=director,
        ))
        self.work.write()

        for email in dict.fromkeys((owner, creator)):
            if email:
                self.rooms.add_person(room.id, email, flush=True)
        for agent in payload.get("participants", []):
            if agent != NO_AGENT:
                self.rooms.add_agent(room.id, agent)
        for raw in payload.get("human_participants") or []:
            email = (raw or "").strip().lower()
            if email and "@" in email:
                self.collaborators.ensure_collaborator(email, change.source or email)
                if email not in self.rooms.human_emails(room.id):
                    self.rooms.add_person(room.id, email)

        groups = payload.get("groups")
        if isinstance(groups, list) and groups:
            available = self.grants.available_groups([group for group in groups if isinstance(group, str)])
            for group in groups:
                if group in available:
                    self.grants.grant_room(room.name, group, creator or change.source)

        saved = replace(change, target=f"channel/{room.name}", metadata={
            **change.metadata,
            "channel_id": str(room.id), "visibility": room.visibility,
            "owner_email": room.owner_email, "channel_name": room.name,
        })
        return self._record(saved)

    def _check_resume(self, payload, human_source, creator):
        name = (payload.get("resume_from") or "").strip()
        previous = self.rooms.room(name) if name else None
        if previous is None:
            return
        if previous.personal:
            raise RoomLifecycleRejected(PERSONAL_ONLY)
        if previous.visibility != "private":
            return
        if not creator and human_source:
            raise RoomLifecycleRejected("private_resume")
        people = {creator} if creator else set()
        for raw in payload.get("human_participants") or []:
            email = raw.strip().lower() if isinstance(raw, str) else ""
            if "@" in email:
                people.add(email)
        if not people.issubset(self.rooms.human_emails(previous.id)):
            raise RoomLifecycleRejected("private_resume")

    def _member_room(self, change, *, adding):
        payload = change.payload or {}
        name = payload.get("channel")
        agent = payload.get("agent_name")
        if not name or not agent:
            return None, agent
        if name.startswith("routines:"):
            raise RoomLifecycleRejected(ROUTINE_LOCKED)
        room = self.rooms.room(name)
        if room is None:
            raise RoomLifecycleRejected("channel_not_found")
        if (adding and agent == "yumi" and self.agents.builtin_assistant()) or room.personal:
            raise RoomLifecycleRejected(PERSONAL_ONLY)
        return room, agent

    def _can_change_member(self, change, room, name, token, bearer, *, adding):
        actor = self.room_access.identify(change.source, token, bearer)
        source = change.source or ""
        legacy = source.startswith("human:") or source in (
            f"openagents:{name}", f"openagents:{room.master_agent}" if room.master_agent else None,
        )
        if adding and not legacy and source.startswith("openagents:"):
            agent = self.agents.agent(source[len("openagents:"):])
            legacy = bool(agent and agent.agent_type == "cloud:openagents")
        if actor.machine:
            return legacy
        email = actor.owner_email if actor.is_agent else actor.email
        owner = (room.owner_email or "").strip().lower()
        people = self.rooms.human_emails(room.id) if email and email != owner and actor.is_admin else ()
        if can_manage_room(email, owner, is_admin=actor.is_admin, people=people):
            return True
        if not self.access.can_view_room(actor, room):
            return False
        agent = self.agents.agent(name)
        if not adding:
            return legacy if actor.is_agent else bool(agent and email and (agent.owner_email or "").lower() == email)
        if not room.members_can_add_agents:
            return False
        if actor.is_agent:
            return legacy
        return bool(actor.email in self.rooms.human_emails(room.id) and agent and self.access.can_use_agent(actor, agent))

    def add_member(self, change: RoomLifecycleEvent, token: str | None, bearer: str | None) -> RoomLifecycleEvent:
        with self._transaction():
            room, agent = self._member_room(change, adding=True)
            if room is not None:
                if not self._can_change_member(change, room, agent, token, bearer, adding=True):
                    raise RoomLifecycleRejected("channel_join_forbidden: you cannot add agents to this thread")
                if self.rooms.agent_membership(room.id, agent) is None:
                    promote = not room.master_agent
                    self.rooms.add_agent(room.id, agent, flush=not promote)
                    if promote:
                        self.rooms.save_master(room.id, agent)
                    self.work.write()
            return self._append_and_commit(change)

    def remove_member(self, change: RoomLifecycleEvent, token: str | None, bearer: str | None) -> RoomLifecycleEvent:
        with self._transaction():
            room, agent = self._member_room(change, adding=False)
            if room is not None:
                if not self._can_change_member(change, room, agent, token, bearer, adding=False):
                    raise RoomLifecycleRejected(
                        "channel_leave_forbidden: only the thread owner, an admin, or the agent owner can remove this agent",
                    )
                membership = self.rooms.agent_membership(room.id, agent)
                if membership is not None:
                    self.rooms.remove_agent(membership)
                    if room.master_agent == agent:
                        candidates = self.rooms.agent_names(room.id)
                        self.rooms.save_master(room.id, candidates[0] if candidates else None)
                    self.work.write()
            return self._append_and_commit(change)

    def record_transfer(self, change: RoomLifecycleEvent) -> RoomLifecycleEvent:
        with self._transaction():
            return self._append_and_commit(change)

    def stage_transfer_room(self, room_id: str, previous_owner: str | None, new_owner: str,
                            audit: RoomLifecycleEvent | None) -> RoomTransferStatus:
        if not self.room_access.workspace_member(new_owner):
            raise RoomLifecycleRejected("The new owner must be a member of this workspace")
        if previous_owner == new_owner:
            return RoomTransferStatus.UNCHANGED
        self.rooms.save_owner(room_id, new_owner, add_to_roster=new_owner not in self.rooms.human_emails(room_id))
        self.work.write()
        if audit is None:
            return RoomTransferStatus.STAGED
        try:
            self._record(audit)
        except Exception as exc:
            # The caller still owns the settings transaction if staging the audit fails.
            raise RoomTransferAuditFailed(room_id) from exc
        return RoomTransferStatus.AUDITED

    def _record(self, change):
        saved = self.rooms.append_lifecycle_event(change)
        self.work.write()
        return saved

    def _commit_event(self, saved):
        if saved.metadata.get("session_error") == "session_revoked":
            raise RoomLifecycleRejected("session_revoked")
        self.work.commit()

    def _append_and_commit(self, change):
        saved = self._record(change)
        self._commit_event(saved)
        return saved
