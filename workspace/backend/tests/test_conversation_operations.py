from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.boundary.conversations import conversation_reads
from app.business.conversations import (
    AssistantHistory, AssistantTimeline, ConversationReads, DirectHistory, HistoryAnchor, HistorySelection,
    LatestHistory, Message, Page, Poll, RoomHistory, SnapshotHistory, UnknownHistoryCursor,
)
from app.models import EventRecord
from app.services.read_state import stored_markers


def reads():
    return ConversationReads(Mock(), Mock(), Mock(), Mock())


def inbox_poll(after):
    return Poll(None, None, None, None, after, None, "asc", 20, None, None, None, set(), None)


def test_read_room_selects_unrecalled_messages_and_leaves_out_routing_copies():
    operations = reads()
    room = RoomHistory("private", LatestHistory(25, 0))

    operations.messages.page.return_value = Page(["visible"])
    assert operations.read_room(room).rows == ["visible"]
    operations.messages.page.assert_called_once_with(room, HistorySelection(exclude_routing=True, unrecalled=True))
    operations.work.commit.assert_called_once()


def test_read_dm_uses_the_conversation_page():
    operations = reads()
    query = Poll(None, None, "human:a,human:b", None, None, None, "desc", 10, None, None, None, set(), None)
    operations.messages.page.return_value = Page(["private reply"])
    assert operations.read_dm(query).rows == ["private reply"]
    operations.messages.page.assert_called_once_with(query)
    operations.work.commit.assert_called_once()


class MemoryThreadMessages:
    def __init__(self, anchors):
        self.anchors = anchors
        self.lookups = []
        self.pages = []

    def history_anchor(self, request, message_id, selection):
        self.lookups.append((request, message_id, selection))
        scope = request.room if isinstance(request, RoomHistory) else (request.sender, request.recipient)
        return self.anchors.get((scope, message_id))

    def page(self, request, selection):
        self.pages.append((request, selection))
        return Page([])


@pytest.mark.parametrize(("target", "scope"), [
    ("channel/work", "work"),
    ("openagents:dot", ("human:reader", "openagents:dot")),
])
def test_thread_history_uses_the_same_eligibility_for_anchor_lookup_and_batches(target, scope):
    anchor = HistoryAnchor(200, "anchor")
    addressed = HistoryAnchor(250, "addressed")
    messages = MemoryThreadMessages({(scope, anchor.id): anchor})
    operations = ConversationReads(Mock(), messages, Mock(), Mock())

    plan = operations.plan_thread_history(target, "human:reader", 300, addressed, anchor.id)
    assert not plan.missing_until_id
    assert plan.after == anchor
    request = plan.batch(19, 32)
    assert request.window == SnapshotHistory(300, 32, 19, addressed.id, anchor)
    if isinstance(request, RoomHistory):
        operations.read_room(request)
    else:
        operations.read_dm(request)
    assert messages.lookups == [(
        plan.request, anchor.id, HistorySelection(exclude_routing=True, unrecalled=True, participant_senders=True),
    )]
    assert messages.pages == [(request, messages.lookups[0][2])]


@pytest.mark.parametrize("until_id", ["missing", "other-thread", "at-snapshot", "later"])
def test_thread_history_falls_back_when_no_anchor_is_visible_in_its_snapshot(until_id):
    messages = MemoryThreadMessages({
        ("elsewhere", "other-thread"): HistoryAnchor(250, "other-thread"),
        ("work", "at-snapshot"): HistoryAnchor(300, "at-snapshot"),
        ("work", "later"): HistoryAnchor(301, "later"),
    })
    operations = ConversationReads(Mock(), messages, Mock(), Mock())
    full = operations.plan_thread_history("channel/work", None, 300, None, None)
    assert messages.lookups == []
    plan = operations.plan_thread_history("channel/work", None, 300, None, until_id)
    assert plan.missing_until_id and plan.after is None
    assert plan.batch(0, 32) == full.batch(0, 32)

    with pytest.raises(UnknownHistoryCursor):
        operations.plan_thread_history("channel/work", None, 300, None, until_id, continuing=True)


def test_thread_history_accepts_the_addressed_message_excluded_from_the_page():
    messages = MemoryThreadMessages({})
    operations = ConversationReads(Mock(), messages, Mock(), Mock())
    addressed = HistoryAnchor(250, "addressed")
    plan = operations.plan_thread_history("channel/work", None, 300, addressed, addressed.id)
    assert not plan.missing_until_id
    assert plan.batch(0, 32).window == SnapshotHistory(300, 32, 0, addressed.id, addressed)
    assert messages.lookups == []


def test_take_inbox_uses_the_agents_cursor_and_keeps_broadcasts(db, workspace):
    wid = workspace["id"]
    items = []
    for timestamp, recipients in enumerate((["agent"], ["agent"], None, ["someone-else"]), 1):
        row = EventRecord(id=str(uuid4()), network_id=wid, type="workspace.message.posted",
                          source="human:person@example.test", target="channel/room", timestamp=timestamp,
                          visibility="channel", payload={"content": f"Message {timestamp}"},
                          metadata_={"target_agents": recipients} if recipients else {})
        items.append(row.id)
        db.add(row)
    db.commit()

    with conversation_reads(db, wid, head=lambda: None) as operations:
        page = operations.take_inbox("agent", inbox_poll(items[0]))
    assert [row.id for row in page.rows] == items[1:3]


def test_take_inbox_rolls_back_if_it_cannot_return_the_page():
    operations = reads()
    operations.inbox.after.side_effect = OSError("note store unavailable")
    with pytest.raises(OSError):
        operations.take_inbox("agent", inbox_poll("1"))
    operations.work.rollback.assert_called_once()
    operations.work.commit.assert_not_called()


def test_mark_read_uses_the_monotonic_marker_write(db, workspace):
    wid = workspace["id"]
    person = "member@example.test"
    with conversation_reads(db, wid) as operations:
        assert operations.mark_read(person, {"dm": 20}) == ({"dm": 20}, {"dm": 20})
        assert operations.mark_read(person, {"dm": 10}) == ({"dm": 20}, {})
        assert operations.mark_read(person, {"dm": 25}) == ({"dm": 25}, {"dm": 25})
    assert stored_markers(db, wid, person, ["dm"]) == {"dm": 25}


def test_read_room_only_marks_the_assistant_note_when_the_page_contains_it():
    operations = reads()
    room = AssistantHistory("private", 19, 10)
    context = Message("context", "ws", "posted", "human:person", room.room, 1, None, None, None)
    note = Message("note", "ws", "posted", "human:owner", room.room, 2, None, None, None)
    operations.notes.read.return_value = Page([context, note], private_note=note)

    page = operations.read_room(room, assistant_page=AssistantTimeline(None, None, "asc", 1))
    assert page.rows == [context] and page.scanned_more
    operations.notes.mark_delivered.assert_not_called()
    page = operations.read_room(room, assistant_page=AssistantTimeline("context", None, "asc", 1))
    assert page.rows == [note] and not page.scanned_more
    operations.notes.mark_delivered.assert_called_once_with(room.room, note.id)
