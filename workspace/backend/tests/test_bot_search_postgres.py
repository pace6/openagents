"""Run the bot searches against PostgreSQL's JSONB, ILIKE and pg_trgm."""

import re

import pytest
from sqlalchemy import insert, text
from sqlalchemy.orm import sessionmaker

from app.boundary.bot_resource_access import knowledge_reader
from app.models import EventRecord, KnowledgeBody, KnowledgeEntry
from app.services import bot_knowledge, bot_rooms
from tests import conftest
from tests.test_bot_tools import ASKER, _rooms_world


@pytest.fixture(autouse=True)
def use_postgres(postgres_scratch, setup_database, monkeypatch):
    engine, _ = postgres_scratch
    with monkeypatch.context() as patch:
        patch.setattr(conftest, "TestingSessionLocal", sessionmaker(bind=engine, autoflush=False))
        yield


def test_bot_searches_room_text_and_knowledge_bodies_in_thai_and_english(db, workspace):
    cfg = _rooms_world(db, workspace)
    wid = workspace["id"]
    terms = {"thai": "ทดสอบการค้นหา", "english": "quasar journal"}
    samples = {"thai": "สวัสดีครับ ทดสอบการค้นหา ภาษาไทย", "english": "Example Quasar Journal in English"}
    bodies = {f"noise-{n}": f"{n} " + ("บันทึกทั่วไปและข่าวประจำวัน" if n % 2 else "ordinary news and updates")
              for n in range(6000)}
    bodies.update(samples)
    db.execute(insert(EventRecord), [
        {"id": f"message-{key}", "network_id": wid, "type": "workspace.message.posted", "target": "channel/sales",
         "source": f"human:{ASKER}", "timestamp": n, "payload": {"content": body}}
        for n, (key, body) in enumerate(bodies.items())
    ] + [
        {"id": "message-status", "network_id": wid, "type": "workspace.message.posted", "target": "channel/sales",
         "source": f"human:{ASKER}", "timestamp": -1,
         "payload": {"content": " ".join(samples.values()), "message_type": "status"}},
        {"id": "message-metadata", "network_id": wid, "type": "workspace.message.posted", "target": "channel/sales",
         "source": f"human:{ASKER}", "timestamp": -2,
         "payload": {"content": "only the content field counts", "fixture": " ".join(samples.values())}},
    ])
    db.execute(insert(KnowledgeEntry), [
        {"id": f"entry-{key}", "workspace_id": wid, "slug": key, "title": f"Entry {key}",
         "created_by": f"human:{ASKER}", "visibility": "public"} for key in bodies
    ])
    db.execute(insert(KnowledgeBody), [{"entry_id": f"entry-{key}", "content": body} for key, body in bodies.items()])
    for table in ("events", "knowledge_entries", "knowledge_bodies"):
        db.execute(text(f"ANALYZE {table}"))
    db.commit()

    for key, term in terms.items():
        room = bot_rooms.search(db, cfg, f"human:{ASKER}", {"query": term})
        assert room["isError"] is False
        transcript = room["content"][0]["text"]
        assert re.findall(r"\(id ([\w-]+)\)", transcript) == [f"message-{key}"]
        assert samples[key] in transcript
        may_read = knowledge_reader(db, wid, cfg.agent_name, ASKER)
        knowledge = bot_knowledge.search(db, wid, cfg.agent_name, ASKER, term, may_read=may_read)
        assert re.findall(r"^- id ([\w-]+)", knowledge, re.M) == [f"entry-{key}"]
        assert samples[key] in knowledge
