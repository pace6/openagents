import pytest

from app.business.network_events import (
    AgentCommand, CommandSessionRevoked, MESSAGE_POSTED, MessagePostingRequired, NetworkEvent,
    OpaqueEventEnvelope, PersonPresence, PersonPresenceKind, RoomAgentWork, WorkspaceEvents,
    agent_work_stopped,
)


class MemoryWork:
    def __init__(self):
        self.pending = []
        self.saved = []
        self.dirty = False

    def open(self):
        assert not self.pending
        self.dirty = False

    def write(self):
        self.dirty = True

    def commit(self):
        assert self.dirty
        self.saved.extend(self.pending)
        self.pending.clear()

    def rollback(self):
        self.pending.clear()


class MemoryCommands:
    def __init__(self, work):
        self.work = work

    def append(self, command):
        self.work.pending.append(command)
        self.work.write()
        return command


class MemoryRecords:
    def __init__(self, work):
        self.work = work
        self.activity = []

    def append(self, record, *, room_activity=None):
        self.work.pending.append(record)
        self.activity.append(room_activity)
        return record


@pytest.mark.parametrize(('kind', 'target', 'room'), [
    ('workspace.message.custom', 'channel/demo', 'demo'),
    ('workspace.message.custom', 'core', None),
    ('vendor.custom', 'channel/demo', None),
])
def test_opaque_record_keeps_envelope_and_updates_activity_for_legacy_prefix(ports, kind, target, room):
    work, commands = ports
    events, presence = MemoryRecords(work), MemoryRecords(work)
    operation = WorkspaceEvents(work, events, commands, presence)
    envelope = OpaqueEventEnvelope('event', 'team', kind, target, 20, {'version': 3}, {}, 'channel')

    saved = operation.record_network_event('service:example', envelope)

    assert saved == NetworkEvent('event', 'team', kind, 'service:example', target, 20, {'version': 3}, {}, 'channel')
    assert work.saved == [saved]
    assert events.activity == [room]
    assert presence.activity == []


@pytest.mark.parametrize('kind', list(PersonPresenceKind))
def test_browser_presence_commits_a_presence_event_without_opaque_activity(ports, kind):
    work, commands = ports
    events, presence = MemoryRecords(work), MemoryRecords(work)
    operation = WorkspaceEvents(work, events, commands, presence)
    record = PersonPresence('event', 'team', kind, 'human:browser', 'core', 20, {'user_id': 'browser'}, {}, 'network')

    assert operation.record_person_presence(record) == record
    assert work.saved == [record]
    assert events.activity == []
    assert presence.activity == [None]


def test_revoked_metadata_rolls_back_opaque_record_and_request_transaction(ports):
    work, commands = ports
    operation = WorkspaceEvents(work, MemoryRecords(work), commands, MemoryRecords(work))
    envelope = OpaqueEventEnvelope('event', 'team', 'vendor.custom', 'core', 20, {},
                                   {'session_error': 'session_revoked'}, 'channel')

    with pytest.raises(CommandSessionRevoked):
        operation.record_network_event('service:example', envelope)

    assert work.saved == work.pending == []


def test_live_message_cannot_be_recorded_as_an_opaque_event(ports):
    work, commands = ports
    events = MemoryRecords(work)
    operation = WorkspaceEvents(work, events, commands, None)
    envelope = OpaqueEventEnvelope("event", "team", MESSAGE_POSTED, "channel/demo", 20, {}, {}, "channel")

    with pytest.raises(MessagePostingRequired):
        operation.record_network_event("human:member", envelope)

    assert work.saved == work.pending == events.activity == []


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
    operation = RoomAgentWork(work, commands, MemoryStopHistory(None, []))

    assert operation.stop_agent_work(stop) == stop
    assert work.saved == [stop]
    assert work.pending == []


def test_legacy_session_revoked_metadata_prevents_a_raw_command_commit(ports):
    work, commands = ports
    command = AgentCommand("command", "team", "human:member", "core", 20,
                           None, {"session_error": "session_revoked"}, "channel")
    with pytest.raises(CommandSessionRevoked):
        WorkspaceEvents(work, None, commands, None).submit_agent_command(command)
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
