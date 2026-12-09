"""PostgreSQL-specific Knowledge candidate matching."""

from sqlalchemy import insert

from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.knowledge import PostgresKnowledgeEntries
from app.models import KnowledgeBody, KnowledgeEntry
from tests.knowledge_characterization_helpers import seed_workspace
from tests.postgres_helpers import pg  # noqa: F401


def test_search_matches_differently_cased_english_body_text(pg, db):
    """KnowledgeEntries.candidates uses PostgreSQL ILIKE. SQLite LIKE also matches this ASCII text."""
    workspace = seed_workspace(db, "knowledge-body-search")
    bodies = {f"noise-{n}": f"{n} ordinary news and updates" for n in range(6000)}
    bodies["english"] = "Example Quasar Journal in English"
    db.execute(insert(KnowledgeEntry), [
        {"id": f"entry-{key}", "workspace_id": workspace["id"], "slug": key, "title": f"Entry {key}",
         "created_by": "human:writer@issue.test", "visibility": "public"} for key in bodies
    ])
    db.execute(insert(KnowledgeBody), [{"entry_id": f"entry-{key}", "content": body} for key, body in bodies.items()])
    db.commit()
    with open_read_scope(db, workspace["id"]):
        assert [hit.entry.id for hit in PostgresKnowledgeEntries().candidates("quasar journal")] == ["entry-english"]
