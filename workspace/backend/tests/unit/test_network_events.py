import pytest

from app.business.network_events import (
    AgentCommand, CommandSessionRevoked, RoomAgentWork, WorkspaceEvents,
)
from app.business.room_post_rules import agent_work_stopped


class MemoryWork:
    def __init__(self):
        self.pending = []
        self.saved = []

    def open(self):
        assert not self.pending

    def commit(self):
        self.saved.extend(self.pending)
        self.pending.clear()

    def rollback(self):
        self.pending.clear()


class MemoryCommands:
    def __init__(self, work):
        self.work = work

    def append(self, command):
        self.work.pending.append(command)
        return command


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
        return self.records


@pytest.fixture
def ports():
    work = MemoryWork()
    return work, MemoryCommands(work)


@pytest.mark.parametrize("room", ["demo", None])
def test_stop_commits_once_with_its_scope_and_leaves_raw_feed_to_the_entry(ports, room):
    work, commands = ports
    stop = AgentCommand("stop", "team", "human:member", "openagents:agent", 20,
                        {"action": "stop", "channel": room}, {}, "direct")
    operation = RoomAgentWork(work, commands)

    assert operation.stop_agent_work(stop) == stop
    assert work.saved == [stop]
    assert work.pending == []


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
    (10, [{"action": "noop"}] * 50 + [{"action": "stop"}], True),
    (10, [{"action": "stop", "channel": "other"}] * 51, False),
])
def test_stop_checks_room_or_workspace_commands_returned_by_history(last_human, rows, expected):
    assert agent_work_stopped(MemoryStopHistory(last_human, rows), "demo") is expected


def test_stop_history_read_failure_leaves_routing_enabled(caplog):
    class UnavailableHistory(MemoryStopHistory):
        def commands_after(self, timestamp, limit):
            raise TimeoutError("control history unavailable")

    assert agent_work_stopped(UnavailableHistory(20, []), "demo") is False
    assert "Stop-state lookup failed" in caplog.text
