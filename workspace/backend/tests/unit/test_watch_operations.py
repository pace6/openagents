from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.business.watches import (
    AgentUse, MonitorRequest, OriginReaders, RoomRead, SavedWake, SubjectTask, WakeRefused,
    WatchCaller, WatchEnrollment, WatchItem, WatchOperations, WatchRecord, WatchRejected, WatchSubject,
)


class MemoryRelaySource:
    def __init__(self, ports, name):
        self.ports = ports
        self.name = name

    def readable_by(self, email):
        return self.ports.room_read(self.name, reader=email, anonymous=email is None).readable


class MemoryWatchPorts:
    def __init__(self):
        self.rows = {}
        self.persisted = {}
        self.rooms = {
            "origin": RoomRead(True, True),
            "work": RoomRead(True, True),
            "other": RoomRead(True, True),
        }
        self.views = {}
        self.source_reads = []
        self.audience = {}
        self.agents = {"agent-alpha": AgentUse(True, True)}
        self.guest = False
        self.workspace_status = "available"
        self.guard = True
        self.tasks = {}
        self.errors = {}
        self.pending = []
        self.messages = []
        self.steps = []

    def get(self, watch_id):
        return self.rows.get(watch_id)

    def active_for(self, workspace, watcher):
        return [row.id for row in self.list_active(workspace, watcher, None)]

    def find_active(self, entry):
        return next((row for row in self.list_active(entry.workspace, entry.watcher, None)
                     if row.enrollment.origin == entry.origin and row.enrollment.subject == entry.subject), None)

    def list_active(self, workspace, watcher, origin):
        return sorted(
            (row for row in self.rows.values() if row.status == "active" and row.enrollment.workspace == workspace
             and (watcher is None or row.enrollment.watcher == watcher)
             and (origin is None or row.enrollment.origin == origin)),
            key=lambda row: row.enrollment.expires_at,
        )

    def save(self, enrollment, fires, watch_id=None):
        if watch_id is None:
            watch_id = str(len(self.rows) + 1)
            self.rows[watch_id] = WatchRecord(watch_id, enrollment, fires, "active")
        else:
            self.rows[watch_id] = replace(self.rows[watch_id], enrollment=enrollment, fires=fires)
        self.steps.append("save")
        return watch_id

    def matching(self, workspace, origin, sender):
        return [row for row in self.rows.values() if row.status == "active"
                and row.enrollment.workspace == workspace
                and row.enrollment.subject in (WatchSubject("thread", origin), WatchSubject("agent", sender))]

    def record_fire(self, watches):
        self.steps.append("counts")
        self.rows.update((watch.id, watch) for watch in watches)

    def expired(self, now, limit):
        return [watch.id for watch in self.rows.values()
                if watch.status == "active" and watch.enrollment.expires_at <= now][:limit]

    def set_status(self, watch_id, status):
        self.rows[watch_id] = replace(self.rows[watch_id], status=status)
        self.steps.append(status)

    @contextmanager
    def begin(self):
        self.steps.append("begin")
        try:
            yield
        except Exception:
            self.rollback()
            raise

    @contextmanager
    def expiry(self):
        yield

    def commit(self):
        self.persisted = dict(self.rows)
        self.messages.extend(self.pending)
        self.pending.clear()
        self.steps.append("commit")

    def rollback(self):
        self.rows = dict(self.persisted)
        self.pending.clear()
        self.steps.append("rollback")

    def room_read(self, name, *, reader=None, anonymous=False):
        return self.views.get((name, reader, anonymous), self.rooms.get(name, RoomRead(False)))

    def room(self, workspace, name, *, anonymous=False):
        return self.room_read(name, anonymous=anonymous)

    def relay_source(self, workspace, name):
        self.source_reads.append(name)
        return MemoryRelaySource(self, name) if self.room_read(name).exists else None

    def agent(self, workspace, name):
        return self.agents.get(name, AgentUse(False))

    def readers(self, workspace, name):
        return self.audience.get(name, OriginReaders(frozenset(), None, False))

    def acting_person(self, workspace, name):
        audience = self.readers(workspace, name)
        return audience.owner if audience.personal else None

    def event_write_allowed(self, workspace):
        return self.guard

    def exists(self, workspace, subject):
        return (self.room(workspace, subject.name).exists if subject.kind == "thread"
                else self.agent(workspace, subject.name).exists)

    def workspace_state(self, workspace):
        return self.workspace_status

    def sender_is_guest(self, workspace, sender):
        return self.guest

    def task(self, workspace, room):
        return self.tasks.get(room)

    def title(self, workspace, room):
        return room

    async def stage(self, wake):
        self.steps.append("stage")
        if wake.origin in self.errors:
            raise self.errors[wake.origin]
        self.pending.append(wake)
        return SavedWake(str(len(self.messages) + 1), "workspace.message.posted", "system:watch",
                         f"channel/{wake.origin}", {"content": wake.content}, wake.watch, 1)

    def publish(self, workspace, wake):
        assert self.messages[-1].origin == wake.target.removeprefix("channel/")
        self.steps.append("publish")

    async def dispatch(self, workspace, wake, *, wait):
        self.steps.append("await hosted" if wait else "schedule hosted")
        if "hosted" in self.errors:
            raise self.errors["hosted"]


@pytest.fixture
def watch():
    ports = MemoryWatchPorts()
    return WatchOperations(ports, ports, ports, ports, ports, ports), ports


def monitor_request(**changes):
    return replace(MonitorRequest("openagents:watcher", "origin", "thread", "work"), **changes)


def reply(**changes):
    return replace(WatchItem("reply-1", "workspace.message.posted", "openagents:agent-alpha", "channel/work",
                             "Done", "chat", "", False, 0), **changes)


def add(ports, identifier, *, watcher="watcher", origin="origin", kind="thread", subject="work",
        note=None, fires=0, overdue=False):
    now = datetime.now(timezone.utc)
    enrollment = WatchEnrollment("ws", watcher, origin, WatchSubject(kind, subject), note,
                                 now + timedelta(minutes=-1 if overdue else 1), 2)
    row = WatchRecord(identifier, enrollment, fires, "active", now if fires else None, now)
    ports.rows[identifier] = row
    ports.persisted[identifier] = row
    return row


@pytest.mark.parametrize(("caller", "fields", "status", "message"), [
    (WatchCaller(None), {"source": "bad"}, 404, "Network not found"),
    (WatchCaller("ws"), {"source": "bad"}, 401, "Invalid credentials"),
    (WatchCaller("ws", True), {"source": "bad", "channel": ""}, 400, "source must be an agent address"),
    (WatchCaller("ws", True), {"channel": ""}, 400, "channel (origin thread) is required"),
    (WatchCaller("ws", True), {"channel": "missing", "subject": "missing"}, 403, "No access to the thread the watch reports to"),
    (WatchCaller("ws", True), {"subject": "origin"}, 400, "You already see your own thread"),
    (WatchCaller("ws", True), {"subject": "missing"}, 404, "Thread not found: missing"),
    (WatchCaller("ws", True), {"subject_kind": "agent", "subject": "watcher"}, 400, "An agent cannot watch itself"),
    (WatchCaller("ws", True), {"subject_kind": "agent", "subject": "missing"}, 404, "Agent not found in this workspace: missing"),
])
def test_monitor_refuses_in_order_without_writing(watch, caller, fields, status, message):
    operations, ports = watch
    with pytest.raises(WatchRejected) as err:
        operations.monitor(caller, monitor_request(**fields))
    assert (err.value.status, str(err.value).startswith(message)) == (status, True)
    assert ports.steps == []


def test_monitor_clamps_rearms_overdue_and_checks_active_cap(watch):
    operations, ports = watch
    old = add(ports, "overdue", fires=1, note="keep me", overdue=True)
    for n in range(19):
        add(ports, str(n), origin=f"room-{n}")
    caller = WatchCaller("ws", True, True)
    started = datetime.now(timezone.utc)
    result, refreshed = operations.monitor(caller, monitor_request(note=" ", minutes=-1, max_fires=500))
    finished = datetime.now(timezone.utc)
    assert refreshed and result == ports.persisted[old.id]
    assert result.fires == 0 and result.last_fired_at == old.last_fired_at and result.created_at == old.created_at
    assert result.enrollment.note == "keep me" and result.enrollment.max_fires == 50
    assert started + timedelta(minutes=1) <= result.enrollment.expires_at <= finished + timedelta(minutes=1)
    with pytest.raises(WatchRejected, match="Too many active watches"):
        operations.monitor(caller, monitor_request(channel="unknown-origin"))
    assert ports.steps == ["begin", "save", "commit"]


def test_list_and_stop_follow_origin_access_and_ignore_the_watcher_identity(watch):
    operations, ports = watch
    overdue = add(ports, "due", watcher="someone-else", overdue=True)
    hidden = add(ports, "hidden", watcher="someone-else", origin="private")
    caller = WatchCaller("ws", True)
    assert operations.list_watches(caller, "openagents:someone-else", None) == [overdue]
    with pytest.raises(WatchRejected, match="No access"):
        operations.stop_watch(caller, hidden.id)
    operations.stop_watch(caller, overdue.id)
    assert ports.persisted[overdue.id].status == "stopped"
    assert ports.steps == ["begin", "stopped", "commit"]


def test_stop_locator_reads_watch_before_workspace_and_leaves_deleted_to_authorization(watch):
    operations, ports = watch
    add(ports, "watch")
    ports.workspace_status = "missing"
    with pytest.raises(WatchRejected, match="Watch not found"):
        operations.workspace_for_watch("missing")
    with pytest.raises(WatchRejected, match="Workspace not found"):
        operations.workspace_for_watch("watch")
    ports.workspace_status = "deleted"
    assert operations.workspace_for_watch("watch") == "ws"
    with pytest.raises(WatchRejected, match="Invalid credentials"):
        operations.stop_watch(WatchCaller("ws"), "watch")
    assert ports.steps == []


def test_wake_groups_matches_and_records_each_fire_before_delivery(watch):
    operations, ports = watch
    add(ports, "thread", subject="task:abc", note="first", fires=1)
    add(ports, "agent", kind="agent", subject="agent-alpha", note="second")
    add(ports, "other", kind="agent", subject="agent-alpha", origin="other", watcher="another")
    ports.rooms["task:abc"] = RoomRead(True, True)
    ports.tasks["task:abc"] = SubjectTask("Inspect", "in_review")
    ports.audience["origin"] = OriginReaders(frozenset(), "owner@example.test", True)
    operations.wake_watchers("ws", reply(target="channel/task:abc", content="x" * 701, status_kind="completed", depth=2))
    first, second = ports.messages
    assert first.watch == {"ids": ["thread", "agent"], "subject_thread": "task:abc", "subject_agent": "agent-alpha",
                           "kind": 'completed; task "Inspect" is now in in review', "source_event_id": "reply-1"}
    assert first.content.split("\n\n")[1] == "x" * 700 + " …"
    assert first.content.endswith("Your note when you set this watch: first | second")
    assert (first.origin, first.watcher, first.depth, first.acting_for) == ("origin", "watcher", 3, "owner@example.test")
    assert (second.origin, second.watcher) == ("other", "another")
    assert ports.persisted["thread"].fires == 2 and ports.persisted["thread"].status == "exhausted"
    assert ports.persisted["agent"].fires == 1
    committed_group = ["begin", "counts", "stage", "commit", "publish", "await hosted"]
    assert ports.steps == committed_group * 2 + ["commit"]
    assert ports.source_reads == ["task:abc", "task:abc"]


@pytest.mark.parametrize("changes", [
    {"source": "human:a"}, {"target": "human:a"}, {"message_type": "thinking"},
    {"content": ""}, {"watch_update": True}, {"type": "other"},
])
def test_nonreply_candidates_never_stage_or_commit_a_wake(watch, changes):
    operations, ports = watch
    add(ports, "watch")
    operations.wake_watchers("ws", reply(**changes))
    assert ports.steps == []


def test_only_readable_private_audiences_get_the_excerpt(watch):
    operations, ports = watch
    add(ports, "watch")
    ports.rooms["work"] = RoomRead(True, False)
    ports.rooms["origin"] = RoomRead(True, False)
    operations.wake_watchers("ws", reply())
    assert not ports.messages
    ports.audience["origin"] = OriginReaders(frozenset({"new@example.test"}), "owner@example.test", False)
    ports.views["work", "owner@example.test", False] = RoomRead(True, True)
    operations.wake_watchers("ws", reply())
    assert not ports.messages
    ports.views["work", "new@example.test", False] = RoomRead(True, True)
    operations.wake_watchers("ws", reply())
    assert [item.origin for item in ports.messages] == ["origin"]
    assert ports.source_reads == ["work"] * 3


def test_personal_origin_can_relay_to_an_empty_audience(watch):
    """The real personal-room predicate requires an owner. This case pins Watch's rule with in-memory facts."""
    operations, ports = watch
    add(ports, "watch")
    ports.rooms["work"] = ports.rooms["origin"] = RoomRead(True, False)
    ports.audience["origin"] = OriginReaders(frozenset(), None, True)
    operations.wake_watchers("ws", reply())
    assert [item.origin for item in ports.messages] == ["origin"]


def test_watch_event_uses_payload_status_before_metadata():
    snapshot = {"payload": {"status_kind": " Completed "}, "metadata": {"status_kind": "FAILED"}}
    assert WatchItem.from_event(snapshot).status_kind == "completed"
    assert WatchItem.from_event({"metadata": snapshot["metadata"]}).status_kind == "failed"


def test_refused_wake_credential_rolls_back_group_before_staging(watch):
    operations, ports = watch
    original = add(ports, "watch")
    ports.guard = False
    operations.wake_watchers("ws", reply())
    assert ports.persisted[original.id] == original
    assert not ports.messages
    assert ports.steps == ["begin", "counts", "rollback", "commit"]


@pytest.mark.asyncio
async def test_refused_expiry_credential_rolls_back_shared_transaction(watch):
    operations, ports = watch
    original = add(ports, "watch", overdue=True)
    ports.guard = False
    await operations.expire_watch(original.id)
    assert ports.persisted[original.id] == original
    assert not ports.messages
    assert ports.steps == ["expired", "rollback", "commit"]


@pytest.mark.parametrize("error", [WakeRefused("guard"), RuntimeError("stage failed")])
def test_failed_stage_rolls_back_while_hosted_failure_keeps_a_later_wake(watch, error):
    operations, ports = watch
    add(ports, "bad")
    add(ports, "good", origin="other")
    ports.errors["origin"] = error
    ports.errors["hosted"] = TimeoutError("provider")
    operations.wake_watchers("ws", reply(message_type="error", status_kind="completed"))
    assert ports.persisted["bad"].fires == 0
    assert ports.persisted["good"].fires == 1
    assert len(ports.messages) == 1 and ports.messages[0].watch["kind"] == "error"
    assert ports.steps == ["begin", "counts", "stage", "rollback", "begin", "counts", "stage",
                           "commit", "publish", "await hosted", "commit"]


@pytest.mark.asyncio
async def test_expiry_selects_due_watches_and_only_the_silent_one_wakes(watch):
    operations, ports = watch
    add(ports, "quiet", fires=1, overdue=True)
    add(ports, "silent", note="remember", overdue=True)
    add(ports, "later")
    now = datetime.now(timezone.utc)
    assert operations.expired_watches(now, 1) == ["quiet"]
    assert ports.steps == []
    for watch_id in operations.expired_watches(now, 50):
        await operations.expire_watch(watch_id)
    assert {key: row.status for key, row in ports.persisted.items()} == {
        "quiet": "expired", "silent": "expired", "later": "active",
    }
    wake, = ports.messages
    assert wake.watch["ids"] == ["silent"] and wake.watch["kind"] == "expired"
    assert "remember" in wake.content
    assert ports.steps == ["expired", "commit", "expired", "stage", "commit", "publish", "schedule hosted", "commit"]
