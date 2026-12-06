import pytest

from app.business.conversations import Poll
from app.business.network_events import (
    AgentCommand, CommandSessionRevoked, NetworkEvent, NetworkEventPage, RoomAgentWork, WorkspaceEvents,
)


class MemoryWork:
    def __init__(self):
        self.pending = []
        self.saved = []
        self.effects = []

    def open(self):
        assert not self.pending

    def after_commit(self, effect):
        self.effects.append(effect)

    def commit(self):
        self.saved.extend(self.pending)
        self.pending.clear()
        for effect in self.effects:
            effect()
        self.effects.clear()

    def rollback(self):
        self.pending.clear()
        self.effects.clear()


class MemoryCommands:
    def __init__(self, work):
        self.work = work
        self.published = []

    def append(self, command):
        self.work.pending.append(command)
        return command

    def feed_effect(self, saved):
        def publish():
            assert saved in self.work.saved
            self.published.append(saved)
        return publish


class MemoryEvents:
    def __init__(self, page):
        self.result = page
        self.requests = []

    def page(self, query):
        self.requests.append(query)
        return self.result


class MemoryStopHistory:
    def __init__(self, last_human, records):
        self.last_human = last_human
        self.records = records

    def latest_human_post_at(self, room):
        assert room == "demo"
        return self.last_human

    def commands_after(self, timestamp, limit):
        assert timestamp == (self.last_human or 0)
        assert limit == 50
        return self.records[:limit]


@pytest.fixture
def ports():
    work = MemoryWork()
    return work, MemoryCommands(work)


def test_poll_passes_the_cursor_visibility_and_scope_to_the_event_port(ports):
    work, commands = ports
    row = NetworkEvent("event", "team", "external.signal", "someone", "core", 10, {}, {}, "channel")
    page = NetworkEventPage([row], {"id": "earlier", "timestamp": 9}, None, False, False, None, None)
    events = MemoryEvents(page)
    query = Poll(None, "core", None, "agent", "earlier", "later", "desc", 12, "external",
                 None, "status", {"channel/private"}, ["human:member"])

    assert WorkspaceEvents(work, events, commands).poll_network_events(query) == page
    assert events.requests == [query]


@pytest.mark.parametrize("commit", [True, False])
def test_model_skill_or_relocation_command_is_staged_and_published_by_the_parent(ports, commit):
    work, commands = ports
    operations = WorkspaceEvents(work, None, commands)

    operations.stage_agent_command("team", "agent", "relocate", {"relocation_id": "move"})
    assert work.saved == [] and commands.published == []
    assert len(work.pending) == 1
    pending = work.pending[0]
    assert (pending.network_id, pending.source, pending.target, pending.visibility) == (
        "team", "human:system", "openagents:agent", "direct",
    )
    assert pending.payload == {"action": "relocate", "relocation_id": "move"}

    if commit:
        work.commit()
        assert work.saved == commands.published == [pending]
    else:
        work.rollback()
        assert work.saved == commands.published == []


@pytest.mark.parametrize("room", ["demo", None])
def test_stop_commits_once_with_its_scope_and_leaves_raw_feed_to_the_entry(ports, room):
    work, commands = ports
    stop = AgentCommand("stop", "team", "human:member", "openagents:agent", 20,
                        {"action": "stop", "channel": room}, {}, "direct")
    operation = RoomAgentWork(work, commands, MemoryStopHistory(10, []))

    assert operation.stop_agent_work(stop) == stop
    assert work.saved == [stop]
    assert commands.published == []


def test_legacy_session_revoked_metadata_prevents_a_raw_command_commit(ports):
    work, commands = ports
    command = AgentCommand("command", "team", "human:member", "core", 20,
                           None, {"session_error": "session_revoked"}, "channel")
    with pytest.raises(CommandSessionRevoked):
        WorkspaceEvents(work, None, commands).submit_agent_command(command)
    assert work.saved == [] and work.pending == []


@pytest.mark.parametrize(("last_human", "rows", "expected"), [
    (None, [{"action": "stop"}], True),
    (10, [{"action": "stop", "channel": "demo"}], True),
    (10, [{"action": "stop", "channel": False}], True),
    (10, [{"action": "stop", "channel": "other"}, {"action": "model.set"}], False),
    (10, [{"action": "noop"}] * 50 + [{"action": "stop"}], False),
])
def test_stop_checks_the_bounded_room_or_workspace_history(ports, last_human, rows, expected):
    work, commands = ports
    controls = RoomAgentWork(work, commands, MemoryStopHistory(last_human, rows))
    assert controls.agent_work_stopped("demo") is expected


def test_stop_history_read_failure_leaves_routing_enabled(ports, caplog):
    class UnavailableHistory(MemoryStopHistory):
        def commands_after(self, timestamp, limit):
            raise TimeoutError("control history unavailable")

    work, commands = ports
    controls = RoomAgentWork(work, commands, UnavailableHistory(20, []))
    assert controls.agent_work_stopped("demo") is False
    assert "Stop-state lookup failed" in caplog.text
