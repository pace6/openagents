"""Run the bot's Knowledge search against PostgreSQL."""

import re

from sqlalchemy import insert, text

from app.boundary.bot_resource_access import knowledge_reader
from app.models import KnowledgeBody, KnowledgeEntry
from app.services import bot_knowledge
from tests.postgres_helpers import pg  # noqa: F401
from tests.test_bot_tools import ASKER, _rooms_world


def test_bot_searches_knowledge_bodies_in_thai_and_english(db, workspace):
    cfg = _rooms_world(db, workspace)
    wid = workspace["id"]
    terms = {"thai": "ทดสอบการค้นหา", "english": "quasar journal"}
    samples = {"thai": "สวัสดีครับ ทดสอบการค้นหา ภาษาไทย", "english": "Example Quasar Journal in English"}
    bodies = {f"noise-{n}": f"{n} " + ("บันทึกทั่วไปและข่าวประจำวัน" if n % 2 else "ordinary news and updates")
              for n in range(6000)}
    bodies.update(samples)
    db.execute(insert(KnowledgeEntry), [
        {"id": f"entry-{key}", "workspace_id": wid, "slug": key, "title": f"Entry {key}",
         "created_by": f"human:{ASKER}", "visibility": "public"} for key in bodies
    ])
    db.execute(insert(KnowledgeBody), [{"entry_id": f"entry-{key}", "content": body} for key, body in bodies.items()])
    for table in ("knowledge_entries", "knowledge_bodies"):
        db.execute(text(f"ANALYZE {table}"))
    db.commit()

    for key, term in terms.items():
        may_read = knowledge_reader(db, wid, cfg.agent_name, ASKER)
        knowledge = bot_knowledge.search(db, wid, cfg.agent_name, ASKER, term, may_read=may_read)
        assert re.findall(r"^- id ([\w-]+)", knowledge, re.M) == [f"entry-{key}"]
        assert samples[key] in knowledge
