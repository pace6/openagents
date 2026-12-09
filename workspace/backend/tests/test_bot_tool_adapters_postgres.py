"""PostgreSQL search using the indexed JSONB text expression."""

from sqlalchemy import insert

from app.infrastructure.postgres.bot_tools import PostgresBotRoomReads
from app.infrastructure.postgres.conversations import open_read_scope
from app.models import EventRecord
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_bot_tool_adapters import bot, post  # noqa: F401 (bot fixture)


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
