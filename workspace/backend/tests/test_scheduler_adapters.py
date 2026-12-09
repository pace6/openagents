"""Database adapter coverage for scoped Watch, Routine and Timer reads and writes."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.boundary import conversations
from app.business.routine_schedule import IntervalSchedule
from app.business.routines import Routine, RoutineReply, TimedReply
from app.business.scheduling import Timer, TimerCancellation
from app.business.watches import SubjectTask, Wake, WatchEnrollment, WatchSubject
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.rooms import PostgresRooms
from app.infrastructure.postgres.routines import PostgresRoutines, open_routine_scope
from app.infrastructure.postgres.shared_facts import PostgresAccess, PostgresAgents
from app.infrastructure.postgres.room_messages import open_room_post_scope
from app.infrastructure.postgres.timers import PostgresTimers
from app.infrastructure.postgres.watches import (
    PostgresWatchMessages, PostgresWatchSubjects, PostgresWatches,
    open_watch_scope,
)
from app.infrastructure.routine_context import RoutineContextPreparation
from app.models import (
    AgentWatch, Channel, ChannelHumanMember, ChannelMember, CloudAgentConfig, EventRecord, KanbanTask, RoutineRecord, TimerRecord,
    Workspace, WorkspaceMember,
)
from app.services.access_model import Principal, create_grant
from app.services import router_model


NOW = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
PAST = NOW - timedelta(minutes=1)
FUTURE = NOW + timedelta(minutes=1)
QUEUE = "routines:agent-alpha"


@pytest.fixture
def networks(db):
    """Create two independent Workspaces without HTTP or unrelated resources."""
    primary, other = (Workspace(id=str(uuid4()), name=name) for name in ("primary", "other"))
    db.add_all([primary, other])
    db.commit()
    return primary.id, other.id


def routine_row(workspace, identifier, **changes):
    """Build a complete persisted routine with named filter controls."""
    return RoutineRecord(**({
        "id": identifier, "workspace_id": workspace, "channel_name": QUEUE, "source_channel_name": "origin",
        "created_by": "agent-alpha", "name": identifier, "message": "Task", "context": "Private",
        "schedule_interval_minutes": 60, "next_fires_at": NOW, "created_at": NOW, "status": "active",
    } | changes))


def watch_row(workspace, identifier, **changes):
    """Build a watch matching the default enrollment unless a control overrides it."""
    return AgentWatch(**({
        "id": identifier, "workspace_id": workspace, "watcher_agent": "watcher", "origin_channel": "origin",
        "subject_kind": "thread", "subject": "work", "expires_at": FUTURE, "created_at": PAST, "status": "active",
    } | changes))


def timer_row(workspace, identifier, **changes):
    """Build a timer with one Workspace, baseline time and channel."""
    return TimerRecord(**({
        "id": identifier, "workspace_id": workspace, "channel_name": "origin", "thread_id": "thread",
        "created_by": "unverified", "message": "Task", "delay_seconds": 60, "fires_at": NOW,
        "created_at": PAST, "status": "active",
    } | changes))


def message(workspace, identifier, timestamp, source, content, *, queue=QUEUE, kind="chat", **payload):
    """Build a routed event or queue reply without invoking the scheduler."""
    return EventRecord(id=identifier, network_id=workspace, type="workspace.message.posted", source=source,
                       target=f"channel/{queue}", timestamp=timestamp, visibility="channel",
                       payload={"content": content, "message_type": kind, **payload})


def test_routine_list_applies_scope_status_and_both_room_keys_before_sorting(db, networks):
    """Routines.list selects one Workspace and orders the remaining rows by next fire."""
    here, other = networks
    db.add_all([
        routine_row(here, "direct", channel_name="origin", source_channel_name=None, next_fires_at=FUTURE),
        routine_row(here, "linked", status="paused", next_fires_at=PAST),
        routine_row(here, "cancelled", status="cancelled"),
        routine_row(here, "different-room", source_channel_name="elsewhere"),
        routine_row(other, "other-workspace"),
    ])
    db.commit()
    with open_routine_scope(db, here):
        routines = PostgresRoutines()
        assert [row.id for row in routines.list(None, "origin")] == ["linked", "direct"]
        assert [row.id for row in routines.list("cancelled", "origin")] == ["cancelled"]
        assert [row.id for row in routines.list("paused", "origin")] == ["linked"]
        assert [(row.id, row.channel_name) for row in routines.list(None, QUEUE)] == [
            ("linked", QUEUE), ("different-room", QUEUE),
        ]
        assert [row.id for row in routines.list("active", QUEUE)] == ["different-room"]


def test_routine_guest_source_read_filters_by_workspace_room_and_status(db, networks):
    """Routines.for_source_room returns active and paused source links in creation order."""
    here, other = networks
    db.add_all([
        routine_row(here, "new"),
        routine_row(here, "old", status="paused", created_at=PAST),
        routine_row(here, "cancelled", status="cancelled"),
        routine_row(here, "different-room", source_channel_name="elsewhere"),
        routine_row(other, "other-workspace"),
    ])
    db.commit()
    with open_routine_scope(db, here):
        assert [row.id for row in PostgresRoutines().for_source_room("origin")] == ["old", "new"]


def test_routine_source_room_does_not_use_foreign_room_with_same_name(db, networks):
    """Rooms.room, read for a routine's source room, checks the Workspace before reading status."""
    here, other = networks
    db.add_all([
        Channel(workspace_id=here, name="origin", title="Local", status="deleted"),
        Channel(workspace_id=other, name="origin", title="Foreign", status="active"),
        Channel(workspace_id=other, name="foreign-only", title="Foreign"),
        Channel(workspace_id=here, name="private-source", title="Private", status="active",
                visibility="private", owner_email="creator@example.test"),
    ])
    db.commit()
    with open_routine_scope(db, here):
        rooms = PostgresRooms()
        assert (rooms.room("private-source").name, rooms.room("private-source").status) == ("private-source", "active")
        assert (rooms.room("origin").name, rooms.room("origin").status) == ("origin", "deleted")
        assert rooms.room("foreign-only") is None


def test_routine_personal_agent_distinguishes_the_installed_assistant(db, networks):
    """Agents.agent, read for a routine's agent, scopes the built-in assistant to the caller's Workspace."""
    primary, other = networks
    for workspace in networks:
        db.add(WorkspaceMember(workspace_id=workspace, agent_name="yumi", agent_type="cloud:openagents"))
    db.add(CloudAgentConfig(workspace_id=primary, agent_name="yumi", provider="openagents", model="test", api_key=""))
    db.commit()
    with open_routine_scope(db, primary):
        assert PostgresAgents().agent("yumi").builtin_assistant
        assert PostgresAgents().agent("another") is None
    with open_routine_scope(db, other):
        assert not PostgresAgents().agent("yumi").builtin_assistant


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True], ids=["no-key", "timeout"])
async def test_routine_context_falls_back_with_no_key_or_provider_timeout(monkeypatch, configured):
    """RoutineContext.prepare uses the fallback when there is no provider key or the call times out."""
    prompts = []

    def fail(**request):
        prompts.append(request["messages"][0]["content"])
        raise TimeoutError("test provider unavailable")

    provider = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fail)))
    monkeypatch.setattr(router_model, "get_router_api_key", lambda: "test-key" if configured else None)
    monkeypatch.setattr(router_model, "get_llm_client", lambda: (provider, "openai"))
    context = await RoutineContextPreparation().prepare("Queue check", "Inspect the queue", "Every 1h",
                                                        "Check the pending reports")
    assert context == "Routine: Queue check\n\nTask: Inspect the queue\nSchedule: Every 1h"
    if configured:
        prompt, = prompts
        assert "Check the pending reports" in prompt
    else:
        assert prompts == []


def test_routine_runs_filters_fire_identity_and_uses_the_fired_agent_until_the_next_queue_fire(db, networks):
    """Routines.runs scopes by Workspace and routine, then bounds replies in the shared queue."""
    here, other = networks
    db.add_all([
        message(here, "legacy", 100, "system:routine", "Untagged fire"),
        message(here, "first", 200, "system:routine", "First", routine_id="routine", routine_agent="agent-alpha"),
        message(here, "reply-first", 210, "openagents:agent-alpha", "First result"),
        message(here, "wrong-agent", 220, "openagents:replacement", "Wrong agent"),
        message(here, "other-routine", 300, "system:routine", "Other", routine_id="other"),
        message(here, "reply-other", 310, "openagents:agent-alpha", "Other result"),
        message(here, "latest", 400, "system:routine", "Latest", routine_id="routine", routine_agent="agent-alpha"),
        message(here, "thinking", 410, "openagents:agent-alpha", "Waiting for tool", kind="thinking"),
        message(other, "foreign", 500, "system:routine", "Other Workspace", routine_id="routine"),
    ])
    db.commit()
    routine = Routine("routine", here, "Name", "Task", None, IntervalSchedule(60), "replacement", QUEUE, NOW)
    with open_routine_scope(db, here):
        store = PostgresRoutines()
        latest, first = store.runs(routine, 50)
        assert (latest.id, latest.next_fire, latest.channel_name) == ("latest", None, QUEUE)
        assert latest.replies == [RoutineReply("thinking", "", "Waiting for tool")]
        assert (first.id, first.next_fire, first.channel_name) == ("first", 300, QUEUE)
        assert first.replies == [RoutineReply("chat", "", "First result")]
        assert store.runs(routine, 1) == [latest]
        other_run, = store.runs(Routine("other", here, "Other", "Task", None, IntervalSchedule(60), "agent-alpha", QUEUE, NOW), 50)
        assert other_run.id == "other-routine"
        assert other_run.replies == [RoutineReply("chat", "", "Other result")]


def test_routine_recent_runs_keeps_only_the_eight_newest_queue_fires_and_replies(db, networks):
    """Routines.recent_runs scopes by room and Workspace and clips the history at its oldest included fire."""
    here, other = networks
    failure = message(here, "error-reply", 910, "openagents:agent-alpha", "Authentication failed")
    failure.metadata_ = {"status_kind": "error"}
    db.add_all([
        failure,
        *(message(here, f"fire-{n}", 100 * n, "system:routine", str(n)) for n in range(1, 11)),
        message(here, "old-reply", 210, "openagents:agent-alpha", "Old"),
        message(here, "queue-answer", 310, "openagents:agent-alpha", "Current"),
        message(here, "foreign-agent", 320, "openagents:someone-else", "Wrong agent"),
        message(here, "wrong-room", 330, "openagents:agent-alpha", "Wrong room", queue="other"),
        message(other, "foreign-fire", 1100, "system:routine", "Wrong Workspace"),
        message(other, "foreign-answer", 1110, "openagents:agent-alpha", "Wrong Workspace"),
    ])
    db.commit()
    with open_routine_scope(db, here):
        history = PostgresRoutines().recent_runs(here, QUEUE, "agent-alpha")
    assert history.fires == tuple(range(1000, 200, -100))
    assert history.replies == (
        TimedReply(310, RoutineReply("chat", "", "Current")),
        TimedReply(910, RoutineReply("chat", "error", "Authentication failed")),
    )


def test_watch_find_active_matches_the_entire_enrollment_key(db, networks):
    """Watches.find_active uses Workspace, watcher, origin, status and the whole subject key."""
    here, other = networks
    db.add_all([
        watch_row(other, "foreign"),
        watch_row(here, "other-kind", subject_kind="agent"),
        watch_row(here, "other-subject", subject="different"),
        watch_row(here, "other-origin", origin_channel="different"),
        watch_row(here, "other-watcher", watcher_agent="different"),
        watch_row(here, "stopped", status="stopped"),
        watch_row(here, "correct", expires_at=PAST),
    ])
    db.commit()
    entry = WatchEnrollment(here, "watcher", "origin", WatchSubject("thread", "work"), "Refresh", NOW, 4)
    with open_watch_scope(db):
        row = PostgresWatches().find_active(entry)
    assert row.id == "correct" and row.enrollment.expires_at == PAST


def test_watch_list_is_scoped_and_includes_unswept_watches_in_expiry_order(db, networks):
    """Watches.list_active applies filters and keeps overdue rows until the sweep changes status."""
    here, other = networks
    db.add_all([
        watch_row(here, "later"),
        watch_row(here, "earlier", expires_at=PAST),
        watch_row(here, "other-watcher", watcher_agent="other", expires_at=PAST),
        watch_row(here, "other-origin", origin_channel="other", expires_at=PAST),
        watch_row(here, "stopped", status="stopped", expires_at=PAST),
        watch_row(other, "foreign", expires_at=PAST),
    ])
    db.commit()
    with open_watch_scope(db):
        assert [row.id for row in PostgresWatches().list_active(here, "watcher", "origin")] == ["earlier", "later"]


def test_watch_active_cap_counts_unswept_rows_for_one_watcher(db, networks):
    """Watches.active_for counts active rows by Workspace and watcher regardless of expiry."""
    here, other = networks
    db.add_all([
        watch_row(here, "active", expires_at=PAST),
        watch_row(here, "stopped", status="stopped", expires_at=PAST),
        watch_row(here, "other-watcher", watcher_agent="other", expires_at=PAST),
        watch_row(other, "foreign", expires_at=PAST),
    ])
    db.commit()
    with open_watch_scope(db):
        assert PostgresWatches().active_for(here, "watcher") == ["active"]


def test_watch_matching_distinguishes_agent_and_thread_subjects(db, networks):
    """Watches.matching finds either subject within one Workspace and active status."""
    here, other = networks
    db.add_all([
        watch_row(here, "thread"),
        watch_row(here, "agent", subject_kind="agent", subject="agent-alpha"),
        watch_row(here, "same-name-but-agent", subject_kind="agent", subject="work"),
        watch_row(here, "same-name-but-thread", subject="agent-alpha"),
        watch_row(here, "exhausted", status="exhausted", fires=2, max_fires=2),
        watch_row(here, "stopped", status="stopped"),
        watch_row(other, "foreign"),
    ])
    db.commit()
    with open_watch_scope(db):
        assert {row.id for row in PostgresWatches().matching(here, "work", "agent-alpha")} == {"thread", "agent"}


def test_relay_source_readable_by_uses_owner_and_room_membership(db, networks):
    """Access.can_view_room, read for a relay source, checks the private subject's readers, including exact room membership."""
    primary, other = networks
    source = Channel(workspace_id=primary, name="secret", status="active", visibility="private",
                     owner_email="adam@example.test")
    foreign = Channel(workspace_id=other, name="secret", status="active", visibility="private",
                      owner_email="adam@example.test")
    db.add_all([source, foreign])
    db.flush()
    db.add_all([
        ChannelHumanMember(channel_id=source.id, user_email="joined@example.test"),
        ChannelHumanMember(channel_id=foreign.id, user_email="mia@example.test"),
    ])
    db.commit()
    with open_watch_scope(db), PostgresWatches().reading(primary):
        room, access = PostgresRooms().room("secret"), PostgresAccess()

        def readable_by(email):
            return access.can_view_room(Principal("human", email=email, workspace_id=primary), room)

        assert readable_by("adam@example.test")
        assert readable_by("joined@example.test")
        assert not readable_by("mia@example.test")
        assert not readable_by("unrelated@example.test")


def test_watch_agent_use_reads_the_sharing_grant_in_its_workspace(db, networks):
    """Agents.agent and Access.can_use_agent, read for a watch, scope the member and honor the person's act grant."""
    here, other = networks
    db.add_all([
        WorkspaceMember(workspace_id=here, agent_name="private-agent", agent_type="claude",
                        owner_email="owner@example.test", visibility="private"),
        WorkspaceMember(workspace_id=other, agent_name="private-agent", agent_type="claude",
                        owner_email="reader@example.test", visibility="private"),
    ])
    db.commit()
    viewer = Principal("human", email="reader@example.test", workspace_id=here)
    with open_watch_scope(db) as scope, PostgresWatches().reading(here):
        scope.viewer = viewer
        agents, access = PostgresAgents(), PostgresAccess()
        agent = agents.agent("private-agent")
        assert agent is not None and not access.can_use_agent(viewer, agent)
        create_grant(db, here, resource_kind="agent", resource_id="private-agent", grantee_kind="human",
                     grantee_id="reader@example.test", rights=["act"], granted_by="owner@example.test")
        db.commit()
        assert access.can_use_agent(viewer, agents.agent("private-agent"))
        assert agents.agent("missing") is None


def test_watch_task_reads_only_the_subject_card_in_its_workspace(db, networks):
    """WatchSubjects.task returns the card title and column for the watched task room."""
    primary, other = networks
    db.add_all([
        KanbanTask(workspace_id=workspace, channel_name=room, title=title, status=status,
                   assignee="agent-alpha", created_by="human:raphael")
        for workspace, room, title, status in [
            (primary, "task:abc", "Ship it", "need_input"),
            (primary, "task:other", "Same Workspace", "done"),
            (other, "task:abc", "Same room name", "done"),
        ]
    ])
    db.commit()
    with open_watch_scope(db):
        assert PostgresWatchSubjects().task(primary, "task:abc") == SubjectTask("Ship it", "need_input")


def test_timer_add_persists_an_unverified_source_and_nonexistent_room(db, networks):
    """Timers.add stores the caller's unverified source and room exactly as given."""
    here, _ = networks
    timer = Timer("timer", here, "nonexistent", None, "unverified", "Task", 86_400, FUTURE)
    with open_read_scope(db, here):
        PostgresTimers().add(timer)
        db.commit()
    with Session(db.get_bind()) as reader:
        row = reader.get(TimerRecord, timer.id)
        assert (row.workspace_id, row.channel_name, row.created_by, row.status, row.delay_seconds) == (
            here, "nonexistent", "unverified", "active", 86_400,
        )


def test_timer_locates_cancellation_by_id_without_request_workspace(db, networks):
    """Timers.cancellation_target resolves the timer's own Workspace and current status."""
    here, other = networks
    db.add(timer_row(here, "specific", status="fired"))
    db.commit()
    with open_read_scope(db, other):
        timers = PostgresTimers()
        assert timers.cancellation_target("specific") == TimerCancellation("specific", here, "fired")
        assert timers.cancellation_target("absent") is None



def test_routine_owner_membership_is_scoped_to_the_current_workspace(db, networks):
    """Agents.agent, read for a routine's owner, finds only an agent registered in the current Workspace."""
    primary, other = networks
    db.add_all([
        WorkspaceMember(workspace_id=primary, agent_name="here", agent_type="claude"),
        WorkspaceMember(workspace_id=other, agent_name="foreign", agent_type="claude"),
    ])
    db.commit()
    with open_routine_scope(db, primary):
        agents = PostgresAgents()
        assert agents.agent("here") is not None
        assert agents.agent("foreign") is None
        assert agents.agent("unknown") is None


def test_watch_room_access_distinguishes_public_private_and_missing_origins(db, networks):
    """Rooms.room and Access.can_view_room, read for a watch, resolve the current Workspace and the reader's access."""
    here, other = networks
    db.add_all([
        Channel(workspace_id=here, name="open", title="Readable", visibility="public"),
        Channel(workspace_id=here, name="private", title="Private", visibility="private",
                owner_email="owner@example.test"),
        Channel(workspace_id=other, name="missing", title="Other Workspace", visibility="public"),
    ])
    db.commit()
    viewer = Principal("human", email="viewer@example.test", workspace_id=here, role="viewer")
    with open_watch_scope(db) as scope, PostgresWatches().reading(here):
        scope.viewer = viewer
        rooms, access = PostgresRooms(), PostgresAccess()
        assert access.can_view_room(viewer, rooms.room("open"))
        assert not access.can_view_room(viewer, rooms.room("private"))
        assert rooms.room("missing") is None


@pytest.mark.asyncio
async def test_watch_stage_preserves_the_excerpt_and_ordered_notes_and_ids(db, networks):
    """WatchMessages.stage preserves the rendered text and ID order when its caller commits."""
    here, _ = networks
    room = Channel(workspace_id=here, name="origin", title="Origin", visibility="public")
    db.add_all([WorkspaceMember(workspace_id=here, agent_name="watcher", agent_type="claude"), room])
    db.flush()
    db.add(ChannelMember(channel_id=room.id, agent_name="watcher"))
    db.commit()
    expected = (
        'Watch update from "Work":\n\n' + "x" * 700 + " …\n\n"
        "Your note when you set this watch: Second note | First note"
    )
    expected_ids = ("watch-b", "watch-a")
    rooms, _, _, schedule = conversations._staging
    adapter = PostgresWatchMessages(rooms, open_room_post_scope, schedule)
    with open_watch_scope(db) as scope:
        scope.workspaces[here] = db.get(Workspace, here)
        saved = await adapter.stage(Wake(here, "watcher", "origin", expected, {"ids": list(expected_ids), "kind": "reply"}, 1, None))
        db.commit()
    with Session(db.get_bind()) as reader:
        row = reader.get(EventRecord, saved.id)
        assert row.payload["content"] == expected
        assert tuple(row.metadata_["watch"]["ids"]) == expected_ids
