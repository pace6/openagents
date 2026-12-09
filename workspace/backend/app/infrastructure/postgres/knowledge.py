"""Knowledge entry reads in the caller's existing PostgreSQL read scope."""

from sqlalchemy import case, func, or_, select

from app.business.knowledge import AgentActGrants, Entry, EntryMetadata, ReadRight, SearchCandidate
from app.infrastructure.postgres.access_resources import (
    agent_usable_by, can_manage, explain, filter_knowledge, resource_for_knowledge, resource_meta,
)
from app.infrastructure.postgres.conversations import _scope_state
from app.infrastructure.postgres.files import _principal
from app.models import KnowledgeBody, KnowledgeEntry, KnowledgeFolder, WorkspaceMember
from app.services.bot_paging import batches
from app.services.event_store import substring_pattern


def _store():
    return _scope_state.get().store


def _entry(row: KnowledgeEntry) -> Entry:
    return Entry(row.id, str(row.workspace_id), row.slug, row.folder_path, row.title, row.description,
                 row.content_size, row.owner, row.visibility, row.created_by, row.updated_by, row.status,
                 row.created_at, row.updated_at)


def _local():
    return select(KnowledgeEntry).where(KnowledgeEntry.workspace_id == _store().workspace_id)


def active_entry_row(db, entry_id):
    return db.execute(select(KnowledgeEntry).where(
        KnowledgeEntry.id == entry_id, KnowledgeEntry.status == "active",
    )).scalar_one_or_none()


def active_key_row(db, workspace_id, key):
    return db.scalars(select(KnowledgeEntry).where(
        KnowledgeEntry.workspace_id == workspace_id, KnowledgeEntry.status == "active",
        or_(KnowledgeEntry.id == key, KnowledgeEntry.slug == key),
    ).limit(1)).first()


class PostgresKnowledgeEntries:
    def folders(self):
        store = _store()
        return list(store.db.scalars(select(KnowledgeFolder.path).where(
            KnowledgeFolder.workspace_id == store.workspace_id,
        ).order_by(KnowledgeFolder.path)))

    def active_id(self, entry_id):
        row = active_entry_row(_store().db, entry_id)
        return _entry(row) if row is not None else None

    def active_slug(self, slug):
        row = _store().db.execute(_local().where(
            KnowledgeEntry.slug == slug, KnowledgeEntry.status == "active",
        )).scalar_one_or_none()
        return _entry(row) if row is not None else None

    def by_id(self, entry_id):
        row = _store().db.get(KnowledgeEntry, entry_id)
        return _entry(row) if row is not None else None

    def active_key(self, key):
        store = _store()
        row = active_key_row(store.db, store.workspace_id, key)
        return _entry(row) if row is not None else None

    def active_ids(self, ids):
        if not ids:
            return set()
        store = _store()
        return set(store.db.scalars(select(KnowledgeEntry.id).where(
            KnowledgeEntry.workspace_id == store.workspace_id, KnowledgeEntry.id.in_(ids),
            KnowledgeEntry.status == "active",
        )))

    def by_ids(self, ids, *, active_only):
        if not ids:
            return []
        query = _local().where(KnowledgeEntry.id.in_(ids))
        if active_only:
            query = query.where(KnowledgeEntry.status == "active")
        return [_entry(row) for row in _store().db.scalars(query)]

    def active_slugs(self, slugs):
        if not slugs:
            return []
        return [_entry(row) for row in _store().db.scalars(_local().where(
            KnowledgeEntry.slug.in_(slugs), KnowledgeEntry.status == "active",
        ))]

    def listing(self, status, *, offset=0, limit=None):
        query = _local()
        if status:
            query = query.where(KnowledgeEntry.status == status)
        query = query.order_by(KnowledgeEntry.updated_at.desc())
        if offset or limit is not None:
            query = query.offset(offset).limit(limit)
        return [_entry(row) for row in _store().db.scalars(query)]

    def count(self, status):
        store = _store()
        return store.db.scalar(select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.workspace_id == store.workspace_id, KnowledgeEntry.status == status,
        )) or 0

    def candidates(self, words):
        store = _store()
        query = _local().where(KnowledgeEntry.status == "active")
        if words:
            like = f"%{words}%"
            metadata_match = or_(
                KnowledgeEntry.title.ilike(like), KnowledgeEntry.description.ilike(like),
                KnowledgeEntry.folder_path.ilike(like), KnowledgeEntry.slug.ilike(like),
            )
            body_match = select(KnowledgeBody.entry_id).where(
                KnowledgeBody.content.ilike(substring_pattern(words), escape="/"),
            )
            query = query.add_columns(metadata_match.label("named")).where(
                or_(metadata_match, KnowledgeEntry.id.in_(body_match)),
            ).order_by(case((metadata_match, 0), else_=1))
        query = query.order_by(KnowledgeEntry.updated_at.desc(), KnowledgeEntry.id.desc())
        for row in batches(lambda offset, size: store.db.execute(query.offset(offset).limit(size)).all()):
            yield SearchCandidate(_entry(row[0]), bool(row.named) if words else False)

    def body(self, entry_id):
        return _store().db.scalar(select(KnowledgeBody.content).where(KnowledgeBody.entry_id == entry_id)) or ""


class PostgresKnowledgeAccess:
    def hold(self, reader):
        return _principal(reader, _store().workspace_id)

    def visible_ids(self, reader, entries):
        store = _store()
        return {entry.id for entry in filter_knowledge(store.db, store.workspace_id, reader, entries)}

    def point(self, reader, entry):
        return self._right(reader, entry, "read")

    def act(self, reader, entry):
        return self._right(reader, entry, "act")

    def _right(self, reader, entry, right):
        store = _store()
        decision = explain(store.db, reader, resource_for_knowledge(entry), right, entry.workspace_id)
        if not decision.allowed:
            return ReadRight.DENIED
        if decision.reason == "inherited_from_owner":
            return ReadRight.INHERITED_FROM_OWNER
        return ReadRight.ALLOWED

    def metadata(self, reader, entry):
        store = _store()
        return EntryMetadata(**resource_meta(store.db, store.workspace_id, reader, resource_for_knowledge(entry)))

    def manageable(self, reader, entry):
        store = _store()
        return can_manage(store.db, reader, resource_for_knowledge(entry), entry.workspace_id)

    def agent_grants(self, agent):
        store = _store()
        grants = agent_usable_by(store.db, store.workspace_id, [agent]).get(agent) or {}
        return AgentActGrants(bool(grants.get("everyone")), bool(grants.get("groups")),
                              grants.get("people", 0), grants.get("agents", 0))

    def owner_email(self, agent):
        store = _store()
        member = store.db.execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == store.workspace_id, WorkspaceMember.agent_name == agent,
        )).scalar_one_or_none()
        return (member.owner_email or "").strip().lower() or None if member else None
