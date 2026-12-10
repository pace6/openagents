"""Watch rules for enrolling, reporting an agent reply, and expiring a watch."""

import asyncio
import logging
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol

from app.business.access import Principal
from app.business.shared_facts import Access, Agents, Rooms


logger = logging.getLogger(__name__)
WATCH_SOURCE = "system:watch"
DEFAULT_MINUTES = 120
MAX_MINUTES = 1440
DEFAULT_MAX_FIRES = 10
MAX_MAX_FIRES = 50
MAX_ACTIVE_PER_WATCHER = 20
EXCERPT_CHARS = 700
DEFAULT_EXPIRY_BATCH = 50

_COMPLETED = frozenset({"completed", "complete", "succeeded", "success", "finished"})
_FAILED = frozenset({"failed", "error", "errored", "cancelled", "canceled"})


class WatchRejected(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class WakeRefused(ValueError):
    """The wake could not be admitted as a room post."""


def bare_agent(value: str) -> str:
    return value.strip().removeprefix("openagents:")


@dataclass(frozen=True)
class WatchCaller:
    workspace: str | None
    credential_allowed: bool = False
    machine: bool = False
    viewer: Principal | None = None


@dataclass(frozen=True)
class WatchSubject:
    kind: Literal["thread", "agent"]
    name: str


@dataclass(frozen=True)
class MonitorRequest:
    source: str
    channel: str
    subject_kind: Literal["thread", "agent"]
    subject: str
    note: str | None = None
    minutes: int | None = None
    max_fires: int | None = None

    @property
    def watcher(self) -> str:
        return bare_agent(self.source) if self.source.startswith("openagents:") else ""

    @property
    def origin(self) -> str:
        return self.channel.strip().removeprefix("channel/")


@dataclass(frozen=True)
class WatchEnrollment:
    workspace: str
    watcher: str
    origin: str
    subject: WatchSubject
    note: str | None
    expires_at: datetime
    max_fires: int


@dataclass(frozen=True)
class WatchRecord:
    id: str
    enrollment: WatchEnrollment
    fires: int
    status: str
    last_fired_at: datetime | None = None
    created_at: datetime | None = None


@dataclass(frozen=True)
class OriginReaders:
    people: frozenset[str]
    owner: str | None
    personal: bool


@dataclass(frozen=True)
class SubjectTask:
    title: str
    status: str


@dataclass(frozen=True)
class WatchItem:
    id: str | None
    type: str | None
    source: str
    target: str
    content: str
    message_type: str
    status_kind: str
    watch_update: bool
    depth: int | str

    @classmethod
    def from_event(cls, event: dict) -> "WatchItem":
        payload = event.get("payload") or {}
        metadata = event.get("metadata") or {}
        return cls(
            event.get("id"), event.get("type"), str(event.get("source") or ""), str(event.get("target") or ""),
            str(payload.get("content") or "").strip(), payload.get("message_type") or "chat",
            str(payload.get("status_kind") or metadata.get("status_kind") or "").strip().lower(),
            bool(metadata.get("watch")), metadata.get("cloud_agent_depth") or 0,
        )

    @property
    def candidate(self) -> bool:
        return bool(
            self.type == "workspace.message.posted" and self.message_type in ("chat", "error")
            and not self.watch_update and self.source.startswith("openagents:")
            and self.target.startswith("channel/") and self.content
        )


@dataclass(frozen=True)
class Wake:
    workspace: str
    watcher: str
    origin: str
    content: str
    watch: dict
    depth: int
    acting_for: str | None


@dataclass(frozen=True)
class SavedWake:
    id: str
    type: str
    source: str
    target: str
    payload: dict
    metadata: dict
    timestamp: int


class WatchWork(Protocol):
    # [DRIVEN-PORT]: WatchWork.begin()
    def begin(self) -> AbstractContextManager[None]:
        """Concept: the Watch read and write scope.
        Contract: joins the transaction the reads opened, or opens one, for a write; rolls back on an
        unhandled failure.
        """

    # [DRIVEN-PORT]: WatchWork.expiry()
    def expiry(self) -> AbstractContextManager[None]:
        """Concept: the Watch read and write scope.
        Contract: opens a savepoint for an expiry while the due pass carries timer writes, keeping their
        pending effects; nothing otherwise.
        """

    # [DRIVEN-PORT]: WatchWork.reading(workspace)
    def reading(self, workspace: str) -> AbstractContextManager[None]:
        """Concept: the Watch read and write scope.
        Contract: makes the Workspace the one Rooms, Agents and Access read on the watch's session, for one
        watch step.
        """

    # [DRIVEN-PORT]: WatchWork.commit()
    def commit(self) -> None:
        """Concept: the Watch read and write scope.
        Contract: releases an expiry savepoint, then commits the session's transaction.
        Not guaranteed: a commit after a database failure that also invalidates the outer transaction.
        """

    # [DRIVEN-PORT]: WatchWork.rollback()
    def rollback(self) -> None:
        """Concept: the Watch read and write scope.
        Contract: rolls back an expiry savepoint, keeping the earlier timer writes and restoring their
        pending effects; without a savepoint, rolls back the session's transaction.
        """


class Watches(Protocol):
    # [DRIVEN-PORT]: Watches.get(watch_id)
    def get(self, watch_id: str) -> WatchRecord | None:
        """Concept: a watch on a participant's progress.
        Contract: returns the watch with the id, or None. No lock.
        """

    # [DRIVEN-PORT]: Watches.find_active(enrollment)
    def find_active(self, enrollment: WatchEnrollment) -> WatchRecord | None:
        """Concept: a watch on a participant's progress.
        Contract: returns an active watch of the same Workspace, watcher, origin and subject, overdue ones
        included, or None. No lock.
        Not guaranteed: one enrollment under concurrent monitor requests.
        """

    # [DRIVEN-PORT]: Watches.active_for(workspace, watcher)
    def active_for(self, workspace: str, watcher: str) -> list[str]:
        """Concept: a watch on a participant's progress.
        Contract: returns the ids of the watcher's active watches. No lock.
        """

    # [DRIVEN-PORT]: Watches.list_active(workspace, watcher, origin)
    def list_active(self, workspace: str, watcher: str | None, origin: str | None) -> list[WatchRecord]:
        """Concept: a watch on a participant's progress.
        Contract: returns the Workspace's active watches, of the watcher and origin when given, soonest
        expiry first. No lock.
        """

    # [DRIVEN-PORT]: Watches.save(enrollment, fires, watch_id)
    def save(self, enrollment: WatchEnrollment, fires: int, watch_id: str | None = None) -> str:
        """Concept: a watch on a participant's progress.
        Contract: stages a new watch, or the refresh of the given one (expiry, fire limit, fire count and
        note); returns its id. The caller owns commit.
        """

    # [DRIVEN-PORT]: Watches.matching(workspace, origin, sender)
    def matching(self, workspace: str, origin: str, sender: str) -> list[WatchRecord]:
        """Concept: a watch on a participant's progress.
        Contract: returns the Workspace's active watches on the room or on the sending agent. No lock.
        """

    # [DRIVEN-PORT]: Watches.record_fire(watches)
    def record_fire(self, watches: list[WatchRecord]) -> None:
        """Concept: a watch on a participant's progress.
        Contract: stages each watch's fire count, fire time and status, and flushes. The caller owns commit.
        """

    # [DRIVEN-PORT]: Watches.expired(now, limit)
    def expired(self, now: datetime, limit: int) -> list[str]:
        """Concept: a watch on a participant's progress.
        Contract: returns up to the limit of active watch ids of any Workspace whose expiry is at or before
        now. No lock.
        Not guaranteed: an order, or that another scheduler does not pick the same watches.
        """

    # [DRIVEN-PORT]: Watches.set_status(watch_id, status)
    def set_status(self, watch_id: str, status: str) -> None:
        """Concept: a watch on a participant's progress.
        Contract: stages the watch's status and flushes. The caller owns commit.
        """


class WatchAccess(Protocol):
    # [DRIVEN-PORT]: WatchAccess.readers(workspace, name)
    def readers(self, workspace: str, name: str) -> OriginReaders:
        """Concept: Watch audience facts.
        Contract: returns the room's people and owner, and whether it is a personal assistant room with
        neither. No lock.
        Not guaranteed: everyone who can read the room through Workspace grants.
        """

    # [DRIVEN-PORT]: WatchAccess.acting_person(workspace, name)
    def acting_person(self, workspace: str, name: str) -> str | None:
        """Concept: Watch audience facts.
        Contract: returns the owner of a personal assistant room, or None for any other room. No lock.
        """

    # [DRIVEN-PORT]: WatchAccess.event_write_allowed(workspace)
    def event_write_allowed(self, workspace: str) -> bool:
        """Concept: Watch audience facts.
        Contract: answers whether the loaded Workspace's shared credential may write an event, with no
        bearer and the member minimum.
        Not guaranteed: that the answer stays true after the read.
        """


class WatchSubjects(Protocol):
    # [DRIVEN-PORT]: WatchSubjects.exists(workspace, subject)
    def exists(self, workspace: str, subject: WatchSubject) -> bool:
        """Concept: facts about the watched subject and its reply.
        Contract: answers whether the room, or the Workspace's agent member, exists. No lock.
        """

    # [DRIVEN-PORT]: WatchSubjects.workspace_state(workspace)
    def workspace_state(self, workspace: str) -> Literal["missing", "deleted", "available"]:
        """Concept: facts about the watched subject and its reply.
        Contract: answers whether the Workspace is missing, deleted or available, and keeps it loaded for
        later reads. No lock.
        """

    # [DRIVEN-PORT]: WatchSubjects.sender_is_guest(workspace, sender)
    def sender_is_guest(self, workspace: str, sender: str) -> bool:
        """Concept: facts about the watched subject and its reply.
        Contract: answers whether the sending agent is a guest's agent. No lock.
        """

    # [DRIVEN-PORT]: WatchSubjects.task(workspace, room)
    def task(self, workspace: str, room: str) -> SubjectTask | None:
        """Concept: facts about the watched subject and its reply.
        Contract: returns the title and column of the Kanban task the room works on, or None. No lock.
        """

    # [DRIVEN-PORT]: WatchSubjects.title(workspace, room)
    def title(self, workspace: str, room: str) -> str | None:
        """Concept: facts about the watched subject and its reply.
        Contract: returns the room's title, or None. No lock.
        """


class WatchMessages(Protocol):
    # [DRIVEN-PORT]: WatchMessages.stage(wake)
    async def stage(self, wake: Wake) -> SavedWake:
        """Concept: the wake post in its origin room.
        Contract: stages the wake through room post staging in the caller's transaction, with the shared
        Workspace credential; a room-post refusal is raised as WakeRefused. The caller owns commit.
        Not guaranteed: that a flushed post is durable before the commit.
        """


class WatchDelivery(Protocol):
    # [DRIVEN-PORT]: WatchDelivery.publish(workspace, wake)
    def publish(self, workspace: str, wake: SavedWake) -> None:
        """Concept: the effects of a committed wake.
        Contract: tries, each on its own, to clear the Workspace's poll cache and to publish the wake.
        Not guaranteed: that a subscriber receives it.
        """

    # [DRIVEN-PORT]: WatchDelivery.dispatch(workspace, wake, *, wait)
    async def dispatch(self, workspace: str, wake: SavedWake, *, wait: bool) -> None:
        """Concept: the effects of a committed wake.
        Contract: invokes the hosted target of the wake, waiting for it when wait, otherwise scheduling it.
        Not guaranteed: hosted completion, including when the due pass's loop ends first.
        """


class WatchFollowUp(Protocol):
    # [DRIVING-PORT]: WatchFollowUp.wake_watchers(workspace, item)
    def wake_watchers(self, workspace: str, item: WatchItem) -> None:
        """Use case: D4.6.
        Concept: waking the agents that watch a room or an agent when it answers, completes or fails.
        Contract: for an agent's nonempty chat or error in a room, wakes each watcher of that room or agent
        once per origin room, in its own unit of work: it counts the fires, exhausting a watch at its limit,
        and posts the wake in the origin, then publishes and dispatches it. It skips a Watch message, a
        guest agent, a missing or deleted Workspace, the watcher's own reply, a reply in the origin, an
        expired watch, and an origin whose readers may not all read the source room. The status is the
        payload's when present and nonempty, else the metadata's. The source room must exist; it is read
        once per group, and the excerpt is allowed when an anonymous person can see it. Otherwise the
        origin must exist and be hidden from that person, and its explicit human members and owner must
        each be able to read the source room; an empty audience in an origin that is not personal is
        refused. Matches are grouped by watcher and origin, and a group's matches count as one wake in the
        group's transaction. Just before staging each wake it asks whether the Workspace's current shared
        credential is accepted for an event write, and refuses the wake when it is not. A wake in a
        personal assistant room carries the room owner's acting identity. After a wake commits, poll-cache
        invalidation and publication on the Workspace event channel are each attempted, then the hosted
        dispatch, which the message follow-up waits on in its background worker; a hosted failure does not
        undo the wake. The message's ordinary committed event hint remains available to connector
        readers. It sends no notification or device push to people. A refused wake, or a post that
        fails before the group commits, rolls back that group; a failed count flush rolls back the group
        and ends the follow-up. It commits once more after the groups. Boundary
        (app/boundary/watches.py) calls it, and so does the startup wiring's follow-up runner.
        Not guaranteed: that the hosted watcher runs.
        """


class WatchPort(WatchFollowUp, Protocol):
    # [DRIVING-PORT]: WatchPort.monitor(caller, request)
    def monitor(self, caller: WatchCaller, request: MonitorRequest) -> tuple[WatchRecord, bool]:
        """Use case: D4.3.
        Concept: an agent watching a room or an agent for progress, reported in its origin room.
        Contract: in one unit of work, saves the watch, or refreshes the matching active one (resetting its
        fires and keeping its note when none is given), and commits; returns it and whether it was a
        refresh. The matching watch is an active one, overdue included, of the same Workspace, watcher,
        origin, subject kind and subject. The duration is 120 minutes by default, clamped to 1 to 1440; the
        fire limit 10 by default, clamped to 1 to 50; the note is trimmed and kept to 500 characters. It
        produces no wake. Unless the caller is the machine, it must read the origin and an
        existing subject room, or use an existing subject agent. It refuses an unknown Workspace (404), bad
        credentials (401), a source that is not an agent or no origin (400), missing access (403), a
        self-watch (400), a missing subject (404) and a 21st active watch of the watcher (400). Routers
        (app/routers/watches.py) call it.
        """

    # [DRIVING-PORT]: WatchPort.list_watches(caller, source, channel)
    def list_watches(self, caller: WatchCaller, source: str | None, channel: str | None) -> list[WatchRecord]:
        """Use case: D4.4.
        Concept: the active watches a participant may see.
        Contract: returns the Workspace's active watches, overdue ones included, of the watcher and origin
        when given, soonest expiry first; a caller that is not the machine sees only those whose origin it
        may read. It refuses an unknown Workspace (404) and bad credentials (401). Routers
        (app/routers/watches.py) call it.
        """

    # [DRIVING-PORT]: WatchPort.workspace_for_watch(watch_id)
    def workspace_for_watch(self, watch_id: str) -> str:
        """Use case: D4.5.
        Concept: the Workspace of a watch, found before its stop is authorized.
        Contract: returns the watch's Workspace id. It refuses a missing watch or Workspace (404). Boundary
        (app/boundary/watches.py) calls it.
        """

    # [DRIVING-PORT]: WatchPort.stop_watch(caller, watch_id)
    def stop_watch(self, caller: WatchCaller, watch_id: str) -> None:
        """Use case: D4.5.
        Concept: a participant stopping an active watch.
        Contract: in one unit of work, marks the watch stopped and commits. It refuses a missing watch or
        Workspace (404), bad credentials (401), a caller that is not the machine and may not read the
        watch's origin (403), and an inactive watch (400). Routers (app/routers/watches.py) call it.
        """

    def expired_watches(self, now: datetime, limit: int) -> list[str]:
        """The ids of up to `limit` active watches due by now. Only the due job calls it."""

    async def expire_watch(self, watch_id: str) -> None:
        """Closes an expired watch. A watch that fired before, or whose Workspace is missing or deleted,
        closes quietly; a watch that never fired closes with one final wake to its watcher in its origin
        room, without quoting the subject or checking the origin's readers again. The closing and the wake
        commit together, then the wake is published and its hosted dispatch is scheduled without waiting.
        A refused wake rolls back the closing, so the watch stays active. Only the due job calls it.
        """


async def expire_watch_batch(watches: WatchPort, now: datetime, limit: int) -> int:
    due = watches.expired_watches(now, limit)
    for watch_id in due:
        await watches.expire_watch(watch_id)
    return len(due)


class WatchOperations:
    def __init__(self, work: WatchWork, watches: Watches, access: WatchAccess, subjects: WatchSubjects,
                 messages: WatchMessages, delivery: WatchDelivery, rooms: Rooms, agents: Agents,
                 room_access: Access):
        self.work = work
        self.watches = watches
        self.access = access
        self.subjects = subjects
        self.messages = messages
        self.delivery = delivery
        self.rooms = rooms
        self.agents = agents
        self.room_access = room_access

    def _readable(self, viewer: Principal | None, name: str) -> bool:
        """An existing room the viewer may read; call it inside `work.reading`."""
        room = self.rooms.room(name)
        return room is not None and self.room_access.can_view_room(viewer, room)

    def monitor(self, caller: WatchCaller, request: MonitorRequest) -> tuple[WatchRecord, bool]:
        workspace = self._authorized(caller, "Network not found")
        watcher, origin = request.watcher, request.origin
        if not watcher:
            raise WatchRejected(400, "source must be an agent address (openagents:<name>)")
        if not origin:
            raise WatchRejected(400, "channel (origin thread) is required")
        subject = WatchSubject(request.subject_kind, request.subject.strip().removeprefix("channel/").removeprefix("openagents:"))
        self._check_subject(caller, workspace, watcher, origin, subject)
        minutes = max(1, min(request.minutes if request.minutes is not None else DEFAULT_MINUTES, MAX_MINUTES))
        max_fires = max(1, min(request.max_fires if request.max_fires is not None else DEFAULT_MAX_FIRES, MAX_MAX_FIRES))
        note = (request.note or "").strip()[:500] or None
        enrollment = WatchEnrollment(workspace, watcher, origin, subject, note,
                                     datetime.now(timezone.utc) + timedelta(minutes=minutes), max_fires)
        existing = self.watches.find_active(enrollment)
        if existing is None and len(self.watches.active_for(workspace, watcher)) >= MAX_ACTIVE_PER_WATCHER:
            raise WatchRejected(400, f"Too many active watches ({MAX_ACTIVE_PER_WATCHER}); stop one first")
        if existing is not None and note is None:
            enrollment = replace(enrollment, note=existing.enrollment.note)
        with self.work.begin():
            watch_id = self.watches.save(enrollment, fires=0, watch_id=existing.id if existing else None)
            self.work.commit()
        return self.watches.get(watch_id), existing is not None

    def list_watches(self, caller: WatchCaller, source: str | None, channel: str | None) -> list[WatchRecord]:
        workspace = self._authorized(caller, "Network not found")
        rows = self.watches.list_active(workspace, bare_agent(source) if source else None,
                                       channel.removeprefix("channel/") if channel else None)
        if caller.machine:
            return rows
        with self.work.reading(workspace):
            return [watch for watch in rows if self._readable(caller.viewer, watch.enrollment.origin)]

    def workspace_for_watch(self, watch_id: str) -> str:
        workspace = self._require_watch(watch_id).enrollment.workspace
        if self.subjects.workspace_state(workspace) == "missing":
            raise WatchRejected(404, "Workspace not found")
        return workspace

    def _require_watch(self, watch_id: str) -> WatchRecord:
        watch = self.watches.get(watch_id)
        if watch is None:
            raise WatchRejected(404, "Watch not found")
        return watch

    def stop_watch(self, caller: WatchCaller, watch_id: str) -> None:
        watch = self._require_watch(watch_id)
        workspace = self._authorized(caller, "Workspace not found")
        if not caller.machine:
            with self.work.reading(workspace):
                readable = self._readable(caller.viewer, watch.enrollment.origin)
            if not readable:
                raise WatchRejected(403, "No access to this watch")
        if watch.status != "active":
            raise WatchRejected(400, f"Watch is already {watch.status}")
        with self.work.begin():
            self.watches.set_status(watch_id, "stopped")
            self.work.commit()

    @staticmethod
    def _authorized(caller: WatchCaller, missing: str) -> str:
        if caller.workspace is None:
            raise WatchRejected(404, missing)
        if not caller.credential_allowed:
            raise WatchRejected(401, "Invalid credentials")
        return caller.workspace

    def _check_subject(self, caller: WatchCaller, workspace: str, watcher: str, origin: str,
                       subject: WatchSubject) -> None:
        if not caller.machine:
            with self.work.reading(workspace):
                self._check_access(caller.viewer, origin, subject)
        if subject.kind == "thread" and subject.name == origin:
            raise WatchRejected(400, "You already see your own thread — watch a different one")
        if subject.kind == "agent" and subject.name == watcher:
            raise WatchRejected(400, "An agent cannot watch itself")
        if not self.subjects.exists(workspace, subject):
            if subject.kind == "thread":
                raise WatchRejected(404, f"Thread not found: {subject.name}")
            raise WatchRejected(404, f"Agent not found in this workspace: {subject.name}")

    def _check_access(self, viewer: Principal | None, origin: str, subject: WatchSubject) -> None:
        if not self._readable(viewer, origin):
            raise WatchRejected(403, "No access to the thread the watch reports to")
        if subject.kind == "thread":
            # A subject that does not exist is refused later as not found.
            room = self.rooms.room(subject.name)
            if room is not None and not self.room_access.can_view_room(viewer, room):
                raise WatchRejected(403, "No access to the thread to watch")
        else:
            agent = self.agents.agent(subject.name)
            if agent is not None and not self.room_access.can_use_agent(viewer, agent):
                raise WatchRejected(403, "No access to the agent to watch")

    def wake_watchers(self, workspace: str, item: WatchItem) -> None:
        if not item.candidate:
            return
        sender, source = item.source.removeprefix("openagents:"), item.target.removeprefix("channel/")
        now = datetime.now(timezone.utc)
        watches = [watch for watch in self.watches.matching(workspace, source, sender)
                   if watch.enrollment.watcher != sender and watch.enrollment.origin != source
                   and watch.enrollment.expires_at > now]
        if (not watches or self.subjects.sender_is_guest(workspace, sender)
                or self.subjects.workspace_state(workspace) != "available"):
            return
        kind = self._kind(workspace, source, item)
        title = self.subjects.title(workspace, source) or source
        depth = int(item.depth) + 1
        groups: dict[tuple[str, str], list[str]] = {}
        for watch in watches:
            groups.setdefault((watch.enrollment.watcher, watch.enrollment.origin), []).append(watch.id)
        for (watcher, origin), ids in groups.items():
            with self.work.reading(workspace):
                relay = may_relay(self.rooms, self.room_access, self.access, workspace, source, origin)
            if not relay:
                logger.info("watches: not relaying %s into %s (its readers may not see it)", source, origin)
                continue
            with self.work.begin():
                group = [self.watches.get(watch_id) for watch_id in ids]
                text = wake_text(sender, source, title, kind, item.content,
                                 [watch.enrollment.note for watch in group if watch.enrollment.note])
                meta = {"ids": ids, "subject_thread": source, "subject_agent": sender,
                        "kind": kind, "source_event_id": item.id}
                self.watches.record_fire([self._fired(watch, now) for watch in group])
                try:
                    asyncio.run(self._emit(workspace, watcher, origin, text, meta, depth, wait=True))
                except Exception:
                    logger.exception("watches: wake-up failed for %s in %s", watcher, origin)
                    self.work.rollback()
        self.work.commit()

    def expired_watches(self, now: datetime, limit: int) -> list[str]:
        return self.watches.expired(now, limit)

    async def expire_watch(self, watch_id: str) -> None:
        with self.work.expiry():
            await self._expire(watch_id)

    async def _expire(self, watch_id: str) -> None:
        watch = self.watches.get(watch_id)
        self.watches.set_status(watch_id, "expired")
        entry = watch.enrollment
        if (watch.fires or 0) > 0 or self.subjects.workspace_state(entry.workspace) != "available":
            self.work.commit()
            return
        text = f"⌛ Watch expired — no reply, error or task change from {entry.subject.kind} {entry.subject.name} before the watch ran out."
        if entry.note:
            text += f"\n\nYour note when you set this watch: {entry.note}"
        text += "\n\nUse read_thread to check on it, and set a new watch if the human still wants updates."
        meta = {"ids": [watch_id], "subject_thread": entry.subject.name if entry.subject.kind == "thread" else None,
                "subject_agent": entry.subject.name if entry.subject.kind == "agent" else None, "kind": "expired"}
        try:
            await self._emit(entry.workspace, entry.watcher, entry.origin, text, meta, 1, wait=False)
        except Exception:
            # A failed flush can prevent rereading the expiry in this transaction.
            # The expiry scope then restores any carried timer transaction.
            stored = self.watches.get(watch_id)
            logger.exception("watches: expiry wake-up failed for %s", stored.id if stored else watch_id)
            self.work.rollback()
        self.work.commit()

    def _kind(self, workspace: str, source: str, item: WatchItem) -> str:
        if item.message_type == "error" or item.status_kind in _FAILED:
            kind = "error"
        elif item.status_kind in _COMPLETED:
            kind = "completed"
        else:
            kind = "reply"
        task = self.subjects.task(workspace, source) if source.startswith("task:") else None
        if task is not None:
            kind += f'; task "{task.title}" is now in {task.status.replace("_", " ")}'
        return kind

    @staticmethod
    def _fired(watch: WatchRecord, now: datetime) -> WatchRecord:
        fires = (watch.fires or 0) + 1
        exhausted = fires >= (watch.enrollment.max_fires or DEFAULT_MAX_FIRES)
        return replace(watch, fires=fires, last_fired_at=now, status="exhausted" if exhausted else watch.status)

    async def _emit(self, workspace: str, watcher: str, origin: str, content: str,
                    meta: dict, depth: int, *, wait: bool) -> None:
        wake = Wake(workspace, watcher, origin, content, meta, depth, self.access.acting_person(workspace, origin))
        try:
            if not self.access.event_write_allowed(workspace):
                raise WakeRefused("rejected by guard")
            saved = await self.messages.stage(wake)
        except WakeRefused as exc:
            logger.warning("watches: wake-up rejected: %s", exc)
            self.work.rollback()
            return
        self.work.commit()
        self.delivery.publish(workspace, saved)
        try:
            await self.delivery.dispatch(workspace, saved, wait=wait)
        except Exception:
            logger.exception("watches: cloud agent invoke failed for %s", watcher)


def may_relay(rooms: Rooms, room_access: Access, access: WatchAccess, workspace: str, source: str,
              origin: str) -> bool:
    """Relay the source room's post into origin only if everyone who reads origin may read the source.

    Call it with `workspace` open for reading.
    """
    def person(email: str | None) -> Principal:
        # No email is the anonymous person.
        return Principal("human", email=email, workspace_id=workspace)

    subject = rooms.room(source)
    if subject is None:
        return False
    if room_access.can_view_room(person(None), subject):
        return True
    destination = rooms.room(origin)
    if destination is None or room_access.can_view_room(person(None), destination):
        return False
    readers = access.readers(workspace, origin)
    people = readers.people | {readers.owner} if readers.owner is not None else readers.people
    if not people and not readers.personal:
        return False
    return all(room_access.can_view_room(person(reader), subject) for reader in people)


def wake_text(sender: str, source: str, title: str, kind: str, content: str, notes: list[str]) -> str:
    excerpt = content if len(content) <= EXCERPT_CHARS else content[:EXCERPT_CHARS] + " …"
    location = f'"{title}" (thread id: {source})' if title != source else f"thread {source}"
    lines = [f"👀 Watch update — {sender} posted in {location} [{kind}]:", "", excerpt]
    if notes:
        lines.extend(("", "Your note when you set this watch: " + " | ".join(notes)))
    return "\n".join(lines)
