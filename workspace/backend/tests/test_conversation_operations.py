from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.boundary.conversations import conversation_reads
from app.business.conversations import (
    AssistantHistory, AssistantTimeline, ConversationReads, HistorySelection, LatestHistory,
    Message, Page, Poll, RoomHistory,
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


def test_mark_read_uses_the_monotonic_marker_write(db, workspace, monkeypatch):
    monkeypatch.setattr("app.read_composition._effects.submit", lambda effect: effect())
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
