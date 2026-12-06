from unittest.mock import Mock

import pytest

from app.business.conversations import ConversationReads, LatestHistory, Page, Poll, RoomHistory


def reads():
    return ConversationReads(Mock(), Mock(), Mock())


def inbox_poll(after):
    return Poll(None, None, None, None, after, None, "asc", 20, None, None, None, set(), None)


def test_read_room_does_not_read_hidden_room():
    operations = reads()
    room = RoomHistory("private", LatestHistory(25, 0))
    assert operations.read_room(room, may_read=False).rows == []
    operations.messages.page.assert_not_called()
    operations.work.open.assert_not_called()

    operations.messages.page.return_value = Page(["visible"])
    assert operations.read_room(room, may_read=True).rows == ["visible"]
    operations.messages.page.assert_called_once_with(room)
    operations.work.commit.assert_called_once()


def test_read_dm_uses_the_conversation_page():
    operations = reads()
    query = Poll(None, None, "human:a,human:b", None, None, None, "desc", 10, None, None, None, set(), None)
    operations.messages.page.return_value = Page(["private reply"])
    assert operations.read_dm(query).rows == ["private reply"]
    operations.messages.page.assert_called_once_with(query)
    operations.work.commit.assert_called_once()


def test_take_inbox_uses_the_agents_cursor_and_keeps_broadcasts():
    operations = reads()
    items = [(1, "human", {"agent"}), (2, "human", {"agent"}),
             (3, "human", None), (4, "human", {"someone-else"})]

    def after(agent, query):
        return Page([item for item in items if item[0] > int(query.after)
                     and (agent in (item[2] or ()) or (item[1] == "human" and item[2] is None))])

    operations.inbox.after.side_effect = after
    query = inbox_poll("1")
    assert operations.take_inbox("agent", query).rows == items[1:3]
    operations.inbox.after.assert_called_once_with("agent", query)
    operations.work.commit.assert_called_once()


def test_take_inbox_rolls_back_if_it_cannot_return_the_page():
    operations = reads()
    operations.inbox.after.side_effect = OSError("note store unavailable")
    with pytest.raises(OSError):
        operations.take_inbox("agent", inbox_poll("1"))
    operations.work.rollback.assert_called_once()
    operations.work.commit.assert_not_called()


def test_mark_read_uses_the_monotonic_marker_write():
    operations = reads()
    stored = {"dm": 20}

    def save_marker(person, markers):
        changed = {name: timestamp for name, timestamp in markers.items() if timestamp > stored[name]}
        stored.update(changed)
        return dict(stored), changed

    operations.messages.save_read_marker.side_effect = save_marker
    assert operations.mark_read("member", {"dm": 10}) == ({"dm": 20}, {})
    assert operations.mark_read("member", {"dm": 25}) == ({"dm": 25}, {"dm": 25})
    assert operations.work.commit.call_count == 2
