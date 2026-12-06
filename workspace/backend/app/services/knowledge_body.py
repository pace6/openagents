"""Access to the Markdown body, separate from knowledge entry metadata."""

from sqlalchemy import select

from app.models import KnowledgeBody


def read(db, entry_id: str) -> str:
    return db.scalar(select(KnowledgeBody.content).where(KnowledgeBody.entry_id == entry_id)) or ""


def write(db, entry_id: str, content: str) -> None:
    body = db.get(KnowledgeBody, entry_id)
    if body is None:
        db.add(KnowledgeBody(entry_id=entry_id, content=content))
    else:
        body.content = content
        body.legacy_file_missing = False
