"""The database-independent adapters for bot tool driven ports."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import insert
from sqlalchemy.orm import Session

from app.business.bot_tools import BotToolActor
from app.infrastructure.bot_post_runtime import LegacyBotContact
from app.infrastructure.postgres.bot_tools import PostgresBotPostingFacts, PostgresBotRoomReads
from app.infrastructure.postgres.conversations import PostgresMessages, open_read_scope
from app.models import Channel, ChannelHumanMember, ChannelMember, EventRecord, User, Workspace, WorkspaceMember, WorkspaceMembership


OWNER = "owner@bot-tools.test"
ASKER = "reader@bot-tools.test"
POSTED = "workspace.message.posted"


@pytest.fixture
def bot(db):
    workspace = Workspace(name="Bot tool adapter", creator_email=OWNER)
    db.add(workspace)
    db.flush()
    return BotToolActor("config", workspace.id, "dot", OWNER)


def post(bot, message_id, timestamp, *, room="sales", source="openagents:dot", content="", meta=None, **fields):
    return dict(id=message_id, network_id=bot.workspace_id, type=POSTED, target=f"channel/{room}", source=source,
                timestamp=timestamp, payload={"content": content, **fields}, metadata_=meta or {})


def test_bot_room_facts_select_current_room_memberships_and_the_requesters_visible_rooms(db, bot):
    """BotRoomReadFacts.rooms excludes private rooms the requester cannot see."""
    reader = User(email=ASKER)
    db.add(reader)
    db.flush()
    db.add(WorkspaceMembership(workspace_id=bot.workspace_id, user_id=reader.id, role="member"))
    for name, visibility, status, joined in (
        ("sales", "public", "active", True), ("board", "private", "active", True),
        ("hr", "public", "active", False), ("closed", "public", "deleted", True),
        ("dm:legacy", "public", "active", True),
    ):
        room = Channel(workspace_id=bot.workspace_id, name=name, title=name, status=status, visibility=visibility)
        db.add(room)
        db.flush()
        if joined:
            db.add(ChannelMember(channel_id=room.id, agent_name=bot.agent_name))
        if name == "board":
            board = room
    db.commit()
    facts = PostgresBotRoomReads()

    with open_read_scope(db, bot.workspace_id):
        assert {room.name for room in facts.rooms(bot, f"human:{ASKER}", bot_self=False)} == {"sales"}
        assert facts.rooms(bot, "human:guest@outside.test", bot_self=False) == ()
        assert {room.name for room in facts.rooms(bot, "openagents:dot", bot_self=True)} == {"sales", "board"}
        db.add(ChannelHumanMember(channel_id=board.id, user_email=ASKER))
        db.commit()
        assert {room.name for room in facts.rooms(bot, f"human:{ASKER}", bot_self=False)} == {"sales", "board"}




def test_bot_room_activity_counts_chat_by_room_newest_first(db, bot):
    """BotRoomReadFacts.activity counts visible chat within the activity window."""
    db.execute(insert(EventRecord), [
        post(bot, "early", 99),
        post(bot, "one", 100),
        post(bot, "two", 101),
        post(bot, "fresher", 110, room="lunch"),
        post(bot, "status", 120, message_type="status"),
        post(bot, "other-room", 130, room="board"),
    ])
    db.commit()

    with open_read_scope(db, bot.workspace_id):
        assert PostgresBotRoomReads().activity(("sales", "lunch"), 100) == [("lunch", 1), ("sales", 2)]


def test_bot_room_recent_limits_only_the_chosen_rooms_chat(db, bot):
    """BotRoomReadFacts.recent returns the newest eligible messages in one room."""
    db.execute(insert(EventRecord), [
        post(bot, "before-window", 99),
        post(bot, "oldest", 100),
        post(bot, "first", 110),
        post(bot, "newest", 120),
        post(bot, "status", 130, message_type="status"),
        post(bot, "other-room", 140, room="board"),
    ])
    db.commit()

    with open_read_scope(db, bot.workspace_id):
        facts = PostgresBotRoomReads()
        assert [row.id for row in facts.recent("sales", 100, 2)] == ["newest", "first"]
        assert [row.id for row in facts.recent("sales", 101, 4)] == ["newest", "first"]


def test_bot_post_retry_key_ignores_old_out_of_scope_and_over_limit_rows(db, bot):
    """BotPostingFacts.used_key scans the requested window of the bot's posts."""
    db.execute(insert(EventRecord), [
        post(bot, "recent", 3000, meta={"post_key": "recent"}),
        post(bot, "outside-window", 999, meta={"post_key": "old"}),
        post(bot, "below-limit", 1000, meta={"post_key": "below-limit"}),
        post(bot, "other-room", 4000, room="lunch", meta={"post_key": "other-room"}),
        post(bot, "other-bot", 5000, source="openagents:other", meta={"post_key": "other-bot"}),
        *[post(bot, f"post-{i}", 1001 + i) for i in range(499)],
    ])
    db.commit()

    with open_read_scope(db, bot.workspace_id):
        facts = PostgresBotPostingFacts()
        assert facts.used_key(bot, "channel/sales", "recent", 1000, 500)
        assert facts.used_key(bot, "channel/sales", "below-limit", 1000, 501)
        for key in ("old", "below-limit", "other-bot", "other-room"):
            assert not facts.used_key(bot, "channel/sales", key, 1000, 500)


def test_bot_posting_room_list_keeps_creation_order(db, bot):
    """BotPostingFacts.joined_rooms orders the bot's room list by creation time."""
    for number in (3, 1, 2):
        room = Channel(workspace_id=bot.workspace_id, name=f"room-{number}", title=f"Room {number}",
                       status="active", created_at=datetime(2026, 1, number, tzinfo=timezone.utc))
        db.add(room)
        db.flush()
        db.add(ChannelMember(channel_id=room.id, agent_name=bot.agent_name))
    db.commit()

    with open_read_scope(db, bot.workspace_id):
        rooms = PostgresBotPostingFacts().joined_rooms(bot)
    assert [room.name for room in rooms] == ["room-1", "room-2", "room-3"]


def test_signed_trigger_reads_only_the_receipt_in_the_runs_workspace(db, bot):
    """ConversationMessages.signed_trigger resolves the receipt in the signed Workspace."""
    other = Workspace(name="Other Workspace", creator_email=OWNER)
    db.add(other)
    db.flush()
    db.execute(insert(EventRecord), [
        post(bot, "signed", 100),
        {**post(bot, "foreign", 101), "network_id": other.id},
    ])
    db.commit()

    with open_read_scope(db, bot.workspace_id):
        messages = PostgresMessages(None)
        assert messages.signed_trigger("signed").id == "signed"
        assert messages.signed_trigger("foreign") is None


def test_bot_contact_commits_the_heartbeat_independently_of_a_post(db, bot):
    """BotContact.touch makes the heartbeat visible to a separate session immediately."""
    db.add(WorkspaceMember(workspace_id=bot.workspace_id, agent_name=bot.agent_name, owner_email=bot.owner_email))
    db.commit()

    with open_read_scope(db, bot.workspace_id):
        LegacyBotContact().touch(bot)
    with Session(db.get_bind()) as reader:
        assert reader.get(WorkspaceMember, (bot.workspace_id, bot.agent_name)).last_heartbeat is not None


def test_bot_room_search_filters_content_before_paging_the_matches(db, bot):
    """BotRoomReadFacts.matches filters eligible room chat by each literal word."""
    db.execute(insert(EventRecord), [
        post(bot, f"noise-{n}", 100 + n, content="ordinary news", unrelated="unique_needle") for n in range(2003)
    ] + [
        post(bot, "first", 90, content="Unique_Needle Quasar Journal"),
        post(bot, "second", 80, content="unique_needle in the report"),
        post(bot, "wildcard", 95, content="uniqueXneedle"),
        post(bot, "status", 96, content="unique_needle", message_type="status"),
        post(bot, "recalled", 97, content="unique_needle", meta={"recalled": True}),
        post(bot, "routing", 98, content="unique_needle", meta={"routing_assignment": True}),
        post(bot, "another-room", 99, room="board", content="unique_needle"),
        post(bot, "thai", 89, content="สวัสดีครับ ทดสอบการค้นหา ภาษาไทย"),
    ])
    db.commit()
    facts = PostgresBotRoomReads()

    with open_read_scope(db, bot.workspace_id):
        assert [row.id for row in facts.matches(("sales",), ("unique_needle",), 0, 1)] == ["first"]
        assert [row.id for row in facts.matches(("sales",), ("unique_needle",), 1, 1)] == ["second"]
        assert facts.matches(("sales",), ("unique_needle",), 2, 1) == ()
        assert [row.id for row in facts.matches(("sales",), ("quasar", "journal"), 0, 20)] == ["first"]
        assert [row.id for row in facts.matches(("sales",), ("ทดสอบการค้นหา",), 0, 20)] == ["thai"]
