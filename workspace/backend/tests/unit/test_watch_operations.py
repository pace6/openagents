from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.business import watches as rules

from app.business.watches import (
    MonitorRequest, OriginReaders, SubjectTask, WakeRefused,
    WatchCaller, WatchEnrollment, WatchItem, WatchOperations, WatchRecord, expire_watch_batch, WatchRejected, WatchSubject,
)
from tests.fakes.watches import ANYONE, PERSON, MemoryWatchPorts, reader
from tests.unit.shared_facts import agent_value


@pytest.fixture
def watch():
    ports = MemoryWatchPorts()
    return WatchOperations(ports, ports, ports, ports, ports, ports, *ports.shared), ports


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
    (WatchCaller("ws", True, viewer=PERSON), {"source": "bad", "channel": ""}, 400, "source must be an agent address (openagents:<name>)"),
    (WatchCaller("ws", True, viewer=PERSON), {"source": "bad", "channel": "missing"}, 400, "source must be an agent address (openagents:<name>)"),
    (WatchCaller("ws", True, viewer=PERSON), {"channel": ""}, 400, "channel (origin thread) is required"),
    (WatchCaller("ws", True, viewer=PERSON), {"channel": "missing", "subject": "missing"}, 403, "No access to the thread the watch reports to"),
    (WatchCaller("ws", True, viewer=PERSON), {"subject": "origin"}, 400, "You already see your own thread — watch a different one"),
    (WatchCaller("ws", True, viewer=PERSON), {"subject": "missing"}, 404, "Thread not found: missing"),
    (WatchCaller("ws", True, viewer=PERSON), {"subject_kind": "agent", "subject": "watcher"}, 400, "An agent cannot watch itself"),
    (WatchCaller("ws", True, viewer=PERSON), {"subject_kind": "agent", "subject": "missing"}, 404, "Agent not found in this workspace: missing"),
])
def test_monitor_refuses_in_order_without_writing(watch, caller, fields, status, message):
    operations, ports = watch
    with pytest.raises(WatchRejected) as err:
        operations.monitor(caller, monitor_request(**fields))
    assert (err.value.status, str(err.value)) == (status, message)
    assert ports.steps == []


def test_monitor_clamps_rearms_overdue_and_checks_active_cap(watch):
    operations, ports = watch
    caller = WatchCaller("ws", True, True)
    started = datetime.now(timezone.utc)
    first, refreshed = operations.monitor(caller, monitor_request(minutes=0, max_fires=99, note="  Remember this  "))
    finished = datetime.now(timezone.utc)
    assert not refreshed and first.enrollment.max_fires == 50
    assert started + timedelta(minutes=1) <= first.enrollment.expires_at <= finished + timedelta(minutes=1)
    last_fire = started - timedelta(minutes=3)
    overdue = replace(first, enrollment=replace(first.enrollment, expires_at=started - timedelta(seconds=1)),
                      fires=3, last_fired_at=last_fire)
    ports.rows[first.id] = ports.persisted[first.id] = overdue
    assert [row.id for row in operations.list_watches(caller, None, None)] == [first.id]
    for n in range(19):
        add(ports, str(n), origin=f"room-{n}")
    with pytest.raises(WatchRejected, match=r"Too many active watches \(20\); stop one first") as refusal:
        operations.monitor(caller, monitor_request(channel="over-limit"))
    assert (refusal.value.status, str(refusal.value)) == (400, "Too many active watches (20); stop one first")
    started = datetime.now(timezone.utc)
    result, refreshed = operations.monitor(caller, monitor_request(note=" ", minutes=1700, max_fires=0))
    finished = datetime.now(timezone.utc)
    assert refreshed and result == ports.persisted[first.id]
    assert result.id == first.id and result.status == "active"
    assert result.fires == 0 and result.last_fired_at == last_fire and result.created_at == first.created_at
    assert result.enrollment.note == "Remember this" and result.enrollment.max_fires == 1
    assert started + timedelta(days=1) <= result.enrollment.expires_at <= finished + timedelta(days=1)
    assert ports.steps == ["begin", "save", "commit"] * 2

    started = datetime.now(timezone.utc)
    again, refreshed = operations.monitor(caller, monitor_request(note=" ", minutes=-1, max_fires=500))
    assert refreshed and again.id == first.id
    assert again.enrollment.note == "Remember this" and again.enrollment.max_fires == 50
    assert started + timedelta(minutes=1) <= again.enrollment.expires_at <= datetime.now(timezone.utc) + timedelta(minutes=1)


def test_single_active_watch_cap_blocks_a_different_subject_kind(watch, monkeypatch):
    operations, ports = watch
    monkeypatch.setattr(rules, "MAX_ACTIVE_PER_WATCHER", 1)
    caller = WatchCaller("ws", True, True)
    row, refreshed = operations.monitor(caller, monitor_request())
    assert not refreshed
    with pytest.raises(WatchRejected, match=r"Too many active watches \(1\)") as refusal:
        operations.monitor(caller, monitor_request(subject_kind="agent", subject="agent-alpha"))
    assert (refusal.value.status, str(refusal.value)) == (400, "Too many active watches (1); stop one first")
    assert ports.persisted == {row.id: row}


def test_monitor_normalizes_new_watch_and_clamps_both_ends(watch):
    operations, ports = watch
    caller = WatchCaller("ws", True, True)
    start = datetime.now(timezone.utc)
    row, refreshed = operations.monitor(caller, monitor_request(subject_kind="agent", subject=" openagents:agent-alpha ",
                                                               minutes=99_999, max_fires=999, note="  Remember  "))
    end = datetime.now(timezone.utc)
    assert not refreshed and row == ports.persisted[row.id]
    assert (row.enrollment.subject, row.enrollment.note, row.enrollment.max_fires) == (
        WatchSubject("agent", "agent-alpha"), "Remember", 50,
    )
    assert start + timedelta(days=1) <= row.enrollment.expires_at <= end + timedelta(days=1)
    again, refreshed = operations.monitor(caller, monitor_request(subject_kind="agent", subject="agent-alpha",
                                                                 minutes=0, max_fires=0, note=" "))
    assert refreshed and again.id == row.id and len(ports.rows) == 1
    assert again.enrollment.note == "Remember" and again.enrollment.max_fires == 1


def test_monitor_respects_private_subjects_for_people_and_skips_origin_checks_for_machines(watch):
    operations, ports = watch
    ports.unreadable_room("private")
    ports.agent_facts.agents["private-agent"] = agent_value("private-agent")
    signed_person = WatchCaller("ws", True, viewer=PERSON)
    for fields, error in (
        ({"channel": "private", "subject": "missing"}, "No access to the thread the watch reports to"),
        ({"subject": "private"}, "No access to the thread to watch"),
        ({"subject_kind": "agent", "subject": "private-agent"}, "No access to the agent to watch"),
    ):
        with pytest.raises(WatchRejected, match=error) as refusal:
            operations.monitor(signed_person, monitor_request(**fields))
        assert refusal.value.status == 403
    assert not ports.rows
    row, _ = operations.monitor(WatchCaller("ws", True, True), monitor_request(channel="private"))
    unknown, _ = operations.monitor(WatchCaller("ws", True, True), monitor_request(channel="missing"))
    assert (row.enrollment.origin, unknown.enrollment.origin) == ("private", "missing")
    ports.room_access.usable_agents.add((PERSON, "private-agent"))
    permitted, _ = operations.monitor(signed_person, monitor_request(subject_kind="agent", subject="private-agent"))
    assert operations.list_watches(signed_person, None, None) == [permitted]


def test_list_and_stop_follow_origin_access_and_ignore_the_watcher_identity(watch):
    operations, ports = watch
    overdue = add(ports, "due", watcher="someone-else", overdue=True)
    hidden = add(ports, "hidden", watcher="someone-else", origin="private")
    caller = WatchCaller("ws", True, viewer=PERSON)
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
    ports.readable_room("task:abc", PERSON, ANYONE)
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
    {"source": "human:a"}, {"target": "human:a"}, {"message_type": "thinking"}, {"message_type": "status"},
    {"content": ""}, {"watch_update": True}, {"type": "other"}, {"type": "network.channel.join"},
])
def test_nonreply_candidates_never_stage_or_commit_a_wake(watch, changes):
    operations, ports = watch
    thread = add(ports, "thread")
    agent = add(ports, "agent", kind="agent", subject="agent-alpha")
    operations.wake_watchers("ws", reply(**changes))
    assert ports.steps == [] and ports.messages == []
    assert ports.persisted == {thread.id: thread, agent.id: agent}


@pytest.mark.parametrize("guard", ["watcher", "origin", "expired", "guest"])
def test_wake_ignores_self_origin_overdue_and_guest_matches(watch, guard):
    operations, ports = watch
    if guard == "watcher":
        row = add(ports, "watch", watcher="agent-alpha")
    elif guard == "origin":
        row = add(ports, "watch", origin="work")
    else:
        row = add(ports, "watch", overdue=guard == "expired")
        ports.guest = guard == "guest"
    operations.wake_watchers("ws", reply())
    assert not ports.messages and ports.persisted[row.id] == row


@pytest.mark.parametrize(("kind", "target", "content", "status", "expected"), [
    ("agent", "other", "done elsewhere", "", "reply"),
    ("thread", "work", "boom", "error", "error"),
])
def test_matching_watch_in_another_thread_and_thread_watch_at_fire_cap(watch, kind, target, content, status, expected):
    operations, ports = watch
    subject = "agent-alpha" if kind == "agent" else "work"
    row = add(ports, "watch", kind=kind, subject=subject)
    ports.titles[target] = "Sales report"
    ports.audience["origin"] = OriginReaders(frozenset({"owner@example.test"}), "owner@example.test", True)
    source = f"channel/{target}"
    operations.wake_watchers("ws", reply(target=source, content=content, status_kind=status))
    operations.wake_watchers("ws", reply(target=source, id="second"))
    operations.wake_watchers("ws", reply(target=source, id="third"))
    first, second = ports.messages
    assert [wake.watch["kind"] for wake in (first, second)] == [expected, "reply"]
    assert first.watch["subject_thread"] == target and first.depth == 1
    assert first.content.startswith("👀 Watch update")
    assert all(piece in first.content for piece in ("agent-alpha", "Sales report", content))
    assert ports.persisted[row.id].fires == 2 and ports.persisted[row.id].status == "exhausted"
    assert ports.persisted[row.id].last_fired_at is not None
    assert ports.steps.count("await hosted") == 2


def test_watch_describes_a_task_waiting_for_input(watch):
    operations, ports = watch
    row = add(ports, "watch", subject="task:abc")
    ports.readable_room("task:abc", PERSON, ANYONE)
    ports.tasks["task:abc"] = SubjectTask("Ship it", "need_input")
    operations.wake_watchers("ws", reply(target="channel/task:abc", content="Which region?"))
    wake, = ports.messages
    assert wake.watch["kind"] == 'reply; task "Ship it" is now in need input'
    assert all(text in wake.content for text in ("Ship it", "need input", "Which region?"))
    assert wake.watch["ids"] == [row.id]


def test_only_readable_private_audiences_get_the_excerpt(watch):
    operations, ports = watch
    add(ports, "allowed")
    add(ports, "empty", origin="empty")
    for name in ("work", "origin", "empty"):
        ports.unreadable_room(name)
    owner = "owner@example.test"
    ports.audience["origin"] = OriginReaders(frozenset(), owner, False)
    ports.readable_room("work", reader(owner))

    operations.wake_watchers("ws", reply(content="Initial answer"))
    ports.audience["origin"] = OriginReaders(frozenset({"new@example.test"}), owner, False)
    operations.wake_watchers("ws", reply(content="Answer after audience changed"))

    wake, = ports.messages
    assert wake.origin == "origin" and "Initial answer" in wake.content
    assert {name: row.fires for name, row in ports.persisted.items()} == {"allowed": 1, "empty": 0}

    ports.readable_room("work", reader("new@example.test"))
    operations.wake_watchers("ws", reply(content="Answer after reader gained access"))

    first, second = ports.messages
    assert first == wake
    assert second.origin == "origin" and "Answer after reader gained access" in second.content
    assert {name: row.fires for name, row in ports.persisted.items()} == {"allowed": 2, "empty": 0}


def test_personal_origin_can_relay_to_an_empty_audience(watch):
    """The real personal-room predicate requires an owner. This case pins Watch's rule with in-memory facts."""
    operations, ports = watch
    add(ports, "watch")
    ports.unreadable_room("work")
    ports.unreadable_room("origin")
    ports.audience["origin"] = OriginReaders(frozenset(), None, True)
    operations.wake_watchers("ws", reply())
    assert [item.origin for item in ports.messages] == ["origin"]


def test_watch_event_uses_payload_status_before_metadata():
    snapshot = {"payload": {"status_kind": " Completed "}, "metadata": {"status_kind": "FAILED"}}
    assert WatchItem.from_event(snapshot).status_kind == "completed"
    assert WatchItem.from_event({"metadata": snapshot["metadata"]}).status_kind == "failed"
    blank = WatchItem.from_event({
        "type": "workspace.message.posted", "source": "openagents:agent-alpha", "target": "channel/work",
        "payload": {"content": "  ", "message_type": "chat"},
    })
    assert blank.content == "" and not blank.candidate


def test_refused_wake_credential_rolls_back_group_before_staging(watch):
    operations, ports = watch
    original = add(ports, "watch")
    ports.guard = False
    operations.wake_watchers("ws", reply())
    assert ports.persisted[original.id] == original
    assert not ports.messages
    assert ports.steps == ["begin", "counts", "rollback", "commit"]


@pytest.mark.asyncio
async def test_refused_expiry_credential_rolls_back_shared_transaction(watch, caplog):
    operations, ports = watch
    original = add(ports, "watch", overdue=True)
    ports.guard = False
    assert await expire_watch_batch(operations, datetime.now(timezone.utc), 50) == 1
    assert [entry.getMessage() for entry in caplog.records].count(
        "watches: wake-up rejected: rejected by guard"
    ) == 1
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
    assert await expire_watch_batch(operations, now, 1) == 1
    assert await expire_watch_batch(operations, now, 1) == 1
    assert {key: row.status for key, row in ports.persisted.items()} == {
        "quiet": "expired", "silent": "expired", "later": "active",
    }
    wake, = ports.messages
    assert wake.watch == {"ids": ["silent"], "kind": "expired",
                          "subject_agent": None, "subject_thread": "work"}
    assert wake.content.startswith("⌛ Watch expired — no reply, error or task change from thread work")
    assert "remember" in wake.content
    assert ports.steps == ["expired", "commit", "expired", "stage", "commit", "publish", "schedule hosted", "commit"]
    assert await expire_watch_batch(operations, now, 50) == 0


@pytest.mark.parametrize(("payload", "metadata", "expected"), [
    ({"content": "default answer"}, {}, "reply"),
    ({"content": "stopped", "message_type": "chat"}, {"status_kind": "cancelled"}, "error"),
], ids=["default-type", "cancelled-chat"])
def test_watch_candidate_handles_default_chat_and_cancelled_status(watch, payload, metadata, expected):
    operations, ports = watch
    add(ports, "watch")
    operations.wake_watchers("ws", WatchItem.from_event({
        "type": "workspace.message.posted", "source": "openagents:agent-alpha", "target": "channel/work",
        "payload": payload, "metadata": metadata,
    }))
    wake, = ports.messages
    assert wake.watch["kind"] == expected


def test_watch_update_keeps_the_original_excerpt_and_matching_note_order(watch):
    operations, ports = watch
    thread_note = "My thread note"
    agent_note = "My agent note"
    add(ports, "thread", note=thread_note)
    add(ports, "agent", kind="agent", subject="agent-alpha", note=agent_note)
    ports.titles["work"] = "Work"
    operations.wake_watchers("ws", reply(content="x" * 701))

    wake, = ports.messages
    notes = {"thread": thread_note, "agent": agent_note}
    watch_ids = wake.watch["ids"]
    assert set(watch_ids) == notes.keys()
    assert wake.content == (
        '👀 Watch update — agent-alpha posted in "Work" (thread id: work) [reply]:\n\n'
        + "x" * 700 + " …\n\nYour note when you set this watch: "
        + " | ".join(notes[watch_id] for watch_id in watch_ids)
    )
