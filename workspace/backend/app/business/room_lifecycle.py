"""Create rooms and change their owners and agent memberships."""

import logging
import time
import uuid
from collections.abc import Collection
from contextlib import contextmanager
from dataclasses import replace

from app.business.access import Principal, normalized_email
from app.business.agent_sharing import valid_email
from app.business.conversations import UnitOfWork
from app.business.message_identity import human_sender_email
from app.business.notifications import NotificationDraft, NotificationStaging
from app.business.pictures import WAVES
from app.business.room_names import PERSONAL_ONLY, is_assistant_room, normalize_visibility
from app.business.rooms import (
    Grants, PersonalRoomNotShareable, RoomAccess, RoomCreation, RoomDraft, RoomIcons, RoomLifecycleEvent,
    RoomLifecycleKind, RoomSettingsCaller, RoomSettingsChanges, RoomSettingsRefused, RoomSettingsTarget,
    RoomStore, RoomTransferStatus, WorkspaceCollaborators,
)
from app.business.shared_facts import Access, Agents

# The loggers today's settings PATCH and its audit staging used, so their records keep their names.
logger = logging.getLogger("app.routers.thread_access")
_audit_logger = logging.getLogger("app.boundary.room_lifecycle")

NO_AGENT = "__no_response__"
ROUTINE_LOCKED = "routine_channel_locked: membership of routines:* is managed by the system"
PERSONAL_NOT_SHAREABLE = "Personal Yumi conversations cannot be shared or have participants added."


class RoomLifecycleRejected(Exception):
    pass


class RoomTransferAuditFailed(Exception):
    """The ownership change was staged before attempting its audit event."""


def can_manage_room(email: str | None, owner_email: str | None, *, is_admin: bool,
                    people: Collection[str]) -> bool:
    return bool(email and (email == owner_email or (is_admin and email in people)))


def _owns(viewer: Principal, owner_email: str | None) -> bool:
    """The caller owns the room: the person, or the owner of the agent that calls."""
    owner = normalized_email(owner_email)
    if not owner:
        return False
    if viewer.is_agent:
        return viewer.owner_email == owner
    return bool(viewer.email) and viewer.email == owner


class RoomLifecycle:
    def __init__(self, work: UnitOfWork, rooms: RoomStore, room_access: RoomAccess, grants: Grants,
                 collaborators: WorkspaceCollaborators, agents: Agents, access: Access,
                 icons: RoomIcons | None = None, notifications: NotificationStaging | None = None):
        self.work = work
        self.rooms = rooms
        self.room_access = room_access
        self.agents = agents
        self.access = access
        self.grants = grants
        self.collaborators = collaborators
        self.icons = icons
        self.notifications = notifications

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

    def update_room_settings(self, caller: RoomSettingsCaller, target: RoomSettingsTarget,
                             changes: RoomSettingsChanges) -> dict:
        """Change a room's icon, visibility, switches and owner, in today's order; returns what changed.

        A refusal saves nothing. An audited transfer commits before its notice is staged, so a failing
        notice leaves the change saved; an unaudited transfer stages its notice before the only commit.
        """
        viewer = caller.viewer
        with self._transaction():
            room = self.rooms.room(target.name)
            if room is None or room.status == "deleted":
                raise RoomSettingsRefused(404, "Thread not found")
            if not self.access.can_view_room(viewer, room) and not caller.admin:
                raise RoomSettingsRefused(404, "Thread not found")
            owner = _owns(viewer, room.owner_email)
            manage = self._can_manage_settings(viewer, room)
            if room.personal and (
                changes.visibility is not None or changes.owner_email is not None
                or changes.participants_can_invite is not None or changes.members_can_add_agents is not None
            ):
                raise PersonalRoomNotShareable(403, PERSONAL_NOT_SHAREABLE)
            changed: dict = {}
            settings: dict = {}

            if changes.icon_given:
                if not viewer.is_human or not owner:
                    raise RoomSettingsRefused(403, "Only the thread owner can change its icon")
                icon = changes.icon.strip() if changes.icon else None
                if icon and any(ord(c) < 32 for c in icon):
                    raise RoomSettingsRefused(400, "Invalid thread icon")
                if icon and not (WAVES.match(icon) or self.icons.uploaded_here(icon)
                                 or (len(icon) <= 32 and ":" not in icon and "/" not in icon)):
                    raise RoomSettingsRefused(400, "A thread icon is waves:<seed>, a picture uploaded here, or an emoji")
                settings["icon"] = changed["icon"] = icon or None

            if changes.visibility is not None:
                visibility = normalize_visibility(changes.visibility)
                if visibility not in ("private", "public"):
                    raise RoomSettingsRefused(400, "visibility must be 'private' or 'public'")
                if not manage:
                    raise RoomSettingsRefused(403, "Only the thread's owner or an admin can change its visibility")
                if visibility != (normalize_visibility(room.visibility, "public") or "public"):
                    settings["visibility"] = changed["visibility"] = visibility
                    if visibility == "private":
                        # Whoever locks it must not lock themselves out; the owner stays in.
                        for person in (normalized_email(viewer.email), normalized_email(room.owner_email)):
                            if person and person not in self.rooms.human_emails(room.id):
                                self.rooms.add_person(room.id, person, flush=True)
                                self.work.write()

            if changes.participants_can_invite is not None:
                if not manage:
                    raise RoomSettingsRefused(403, "Only the thread's owner or an admin can change this switch")
                if bool(changes.participants_can_invite) != bool(room.participants_can_invite):
                    settings["participants_can_invite"] = changed["participants_can_invite"] = bool(
                        changes.participants_can_invite)

            if changes.members_can_add_agents is not None:
                if not manage:
                    raise RoomSettingsRefused(403, "Only the thread's owner or an admin can change this switch")
                if changes.members_can_add_agents != room.members_can_add_agents:
                    settings["members_can_add_agents"] = changed["members_can_add_agents"] = (
                        changes.members_can_add_agents)

            if settings:
                self.rooms.save_settings(room.id, settings)
                self.work.write()

            if changes.owner_email is not None:
                self._transfer(caller, target, room, owner, changes.owner_email, changed)

            self.work.commit()
            return changed

    def _can_manage_settings(self, viewer: Principal, room) -> bool:
        """Normal room controls require ownership, or an admin who has joined; a machine credential passes."""
        if viewer.machine:
            return True
        email = viewer.owner_email if viewer.is_agent else viewer.email
        owner = normalized_email(room.owner_email)
        people = self.rooms.human_emails(room.id) if email and email != owner and viewer.is_admin else ()
        return can_manage_room(email, owner, is_admin=viewer.is_admin, people=people)

    def _transfer(self, caller, target, room, owner, requested, changed):
        viewer = caller.viewer
        new_owner = normalized_email(requested)
        if not valid_email(new_owner):
            raise RoomSettingsRefused(400, "owner_email must be a valid email")
        if not (owner or caller.admin):
            raise RoomSettingsRefused(403, "Only the thread's owner can hand it over; an admin can force a transfer")
        previous = normalized_email(room.owner_email)
        forced = not owner
        source = f"human:{viewer.email}" if viewer.email else "system:sharing"
        audit = None
        # Today's event guard on the audit: it passes with the Workspace's own token, or with none when the
        # Workspace does not require sign-in. A sign-in-only Workspace without a token transfers unaudited.
        if target.workspace_token or not target.require_login:
            audit = RoomLifecycleEvent(
                str(uuid.uuid4()), target.workspace, RoomLifecycleKind.TRANSFER, source, f"channel/{room.name}",
                int(time.time() * 1000),
                {"channel": room.name, "from": previous, "to": new_owner, "by": viewer.email or viewer.label,
                 "forced": forced},
                {"sender_email": viewer.email} if viewer.email else {}, "channel",
            )
        try:
            status = self._stage_transfer(room.id, previous, new_owner, audit)
        except RoomLifecycleRejected as exc:
            raise RoomSettingsRefused(400, str(exc)) from exc
        except RoomTransferAuditFailed:
            _audit_logger.warning("thread_access: transfer event failed for %s", room.name, exc_info=True)
            status = RoomTransferStatus.STAGED
        if status is RoomTransferStatus.UNCHANGED:
            return
        changed["owner_email"] = new_owner
        if status is RoomTransferStatus.AUDITED:
            try:
                self.work.commit()
            except Exception:
                logger.warning("thread_access: transfer event failed for %s", room.name, exc_info=True)
        if new_owner != viewer.email:
            self.notifications.notify(target.workspace, NotificationDraft(
                source=source, title=f"{caller.actor_name} made you the owner of {room.title or room.name}",
                message="You now control who can see this thread.", channel_name=room.name,
                recipient_email=new_owner, kind="share", action_ref=f"channel:{room.name}",
            ))
            self.work.write()
        logger.info("thread_access: %s transferred %s from %s to %s (forced=%s)",
                    viewer.email or viewer.label, room.name, previous, new_owner, forced)

    def _stage_transfer(self, room_id: str, previous_owner: str | None, new_owner: str,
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
            # The settings change stays staged if staging the audit fails.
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
