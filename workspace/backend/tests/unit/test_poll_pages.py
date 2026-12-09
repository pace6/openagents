"""Read poll cursors and visibility through the existing driving ports."""

from dataclasses import replace

import pytest

from app.business.conversations import ConversationReads, Message, Page, Poll, RoomHidden
from app.business.network_events import NetworkEvent, NetworkEventPage, WorkspaceEvents
from tests.unit.test_direct_messages import MemoryWork


def poll(*, channel=None, target=None, event_type="workspace.message.posted", after=None, before=None,
         limit=50, search=None, hidden=()):
    return Poll(channel, target, None, None, after, before, "asc", limit, event_type, search, None, set(hidden), None)


def message(message_id, timestamp, target="channel/general", content=None):
    return Message(message_id, "workspace", "workspace.message.posted", "human:mia@acme.test",
                   target, timestamp, {"content": content or message_id}, {}, "channel")


def network_page(rows):
    return NetworkEventPage(rows, None, None, False, False, None, None)


class MemoryPages:
    def __init__(self, events, page_factory):
        self.events = events
        self.page_factory = page_factory
        self.requests = []

    def page(self, request):
        self.requests.append(request)
        target = f"channel/{request.channel}" if request.channel else request.target
        ordered = sorted(self.events, key=lambda event: (event.timestamp, event.id))
        positions = {event.id: i for i, event in enumerate(ordered)}
        start = positions[request.after] + 1 if request.after else 0
        end = positions[request.before] if request.before else len(ordered)
        rows = [event for event in ordered[start:end] if event.target not in request.hidden_targets
                and (target is None or event.target == target)
                and (not request.search or request.search in event.payload.get("content", ""))]
        if request.sort == "desc":
            rows.reverse()
        return self.page_factory(rows[:request.limit + 1])


class MemoryInbox:
    def __init__(self, agent, pages):
        self.agent = agent
        self.pages = pages

    def after(self, agent, request):
        assert agent == self.agent
        return self.pages[request.after]


@pytest.mark.parametrize(("raw_page", "after", "limit", "expected_next", "has_more"), [
    pytest.param(Page([message("ev-a", 1000)], scanned_cursor="last-scanned", scanned_more=True),
                 None, 2, "last-scanned", True, id="last-scanned"),
    pytest.param(Page([message("ev-a", 1000), message("ev-ab", 1002)],
                      head_snapshot={"id": "ev-noresp", "timestamp": 1005}),
                 None, 50, "ev-noresp", False, id="drained-stream-tip"),
    pytest.param(Page([message("newer", 2)], after_position={"id": "root", "timestamp": 1}),
                 "root", 500, "newer", False, id="returned-event"),
])
def test_take_inbox_selects_the_resume_cursor_from_the_page(raw_page, after, limit, expected_next, has_more):
    reads = ConversationReads(MemoryWork(), None, MemoryInbox("alpha", {after: raw_page}), None)

    page = reads.take_inbox("alpha", poll(after=after, limit=limit))

    assert page.rows == raw_page.rows
    assert page.has_more is has_more
    assert page.next_cursor == expected_next


def test_poll_network_events_reports_the_limited_before_and_after_page():
    event_type = "extension.sample.recorded"
    first, second = [NetworkEvent(f"ev-{i}", "workspace", event_type, "service:sample", "core", i,
                                  {"nested": ["opaque", i]}, {"label": "known to the caller"}, "public")
                     for i in (1, 2)]
    operations = WorkspaceEvents(MemoryWork(), MemoryPages([first, second], network_page), None, None)
    request = poll(event_type=event_type, target="core", limit=1)

    first_page = operations.poll_network_events(request)
    after_page = operations.poll_network_events(replace(request, after=first_page.newest_id))
    before_page = operations.poll_network_events(replace(request, before=after_page.oldest_id))

    assert (first_page.rows, first_page.oldest_id, first_page.newest_id, first_page.has_more) == (
        [first], first.id, first.id, True,
    )
    assert (after_page.rows, after_page.oldest_id, after_page.newest_id, after_page.has_more) == (
        [second], second.id, second.id, False,
    )
    assert before_page.rows == first_page.rows


@pytest.mark.parametrize("hidden", [True, False], ids=["outside", "member"])
def test_read_room_refuses_the_hidden_room_and_reads_it_for_its_member(hidden):
    target = "channel/secret-3"
    private = message("private", 1, target, "the launch codes")
    messages = MemoryPages([private], Page)
    reads = ConversationReads(MemoryWork(), messages, None, None)
    request = poll(channel="secret-3", hidden=[target] if hidden else [])

    if hidden:
        with pytest.raises(RoomHidden, match="^No access to this thread$"):
            reads.read_room(request)
        assert messages.requests == []
    else:
        assert [entry.payload["content"] for entry in reads.read_room(request).rows] == ["the launch codes"]


@pytest.mark.parametrize(("hidden", "search"), [
    pytest.param(True, None, id="outside"),
    pytest.param(True, "launch", id="outside-search"),
    pytest.param(False, "launch", id="machine-search"),
])
def test_cross_room_poll_uses_the_callers_hidden_targets(hidden, search):
    target = "channel/secret-3"
    private = NetworkEvent("private", "workspace", "workspace.message.posted", "human:mia@acme.test",
                           target, 1, {"content": "the launch codes"}, {}, "channel")
    events = MemoryPages([private], network_page)
    operations = WorkspaceEvents(MemoryWork(), events, None, None)
    request = poll(event_type="workspace.message", search=search, hidden=[target] if hidden else [])

    page = operations.poll_network_events(request)

    assert [event.target for event in page.rows] == ([] if hidden else [target])
