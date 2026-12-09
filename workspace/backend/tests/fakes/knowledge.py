"""In-memory Knowledge entry and access facts for unit tests."""

from datetime import datetime, timezone

from app.business.knowledge import AgentActGrants, Entry, EntryMetadata, ReadRight


def entry(key, *, slug=None, title=None, status="active", description=None, created_at=None, updated_at=None):
    return Entry(key, "knowledge-workspace", slug or key, "", title or key, description, 0, None, "public",
                 "human:writer@issue.test", None, status, created_at or datetime(2026, 12, 9, tzinfo=timezone.utc),
                 updated_at)


class MemoryKnowledgeEntries:
    def __init__(self, entries=(), bodies=None, matches=()):
        self.entries = {entry.id: entry for entry in entries}
        self.bodies = bodies or {}
        self.matches = list(matches)
        self.body_reads = []
        self.list_calls = []
        self.count_calls = []

    def by_id(self, entry_id):
        return self.entries.get(entry_id)

    def active_id(self, entry_id):
        return next((entry for entry in self.by_ids([entry_id], active_only=True)), None)

    def active_slug(self, slug):
        return next(iter(self.active_slugs([slug])), None)

    def active_key(self, key):
        return self.active_id(key) or self.active_slug(key)

    def by_ids(self, ids, *, active_only):
        return [entry for entry in self.entries.values()
                if entry.id in ids and (not active_only or entry.status == "active")]

    def active_slugs(self, slugs):
        return [entry for entry in self.entries.values() if entry.status == "active" and entry.slug in slugs]

    def active_ids(self, ids):
        return {entry.id for entry in self.by_ids(ids, active_only=True)}

    def listing(self, status, *, offset=0, limit=None):
        self.list_calls.append((status, offset, limit))
        candidates = [entry for entry in self.entries.values() if not status or entry.status == status]
        end = None if limit is None else offset + limit
        return candidates[offset:end]

    def count(self, status):
        self.count_calls.append(status)
        return sum(entry.status == status for entry in self.entries.values())

    def candidates(self, words):
        yield from self.matches

    def body(self, entry_id):
        self.body_reads.append(entry_id)
        return self.bodies.get(entry_id, "")


class MemoryKnowledgeAccess:
    def __init__(self, *, rights=None, visible=None, shared=False):
        self.rights = rights or {}
        self.visible = visible
        self.shared = shared
        self.point_reads = []
        self.metadata_reads = []
        self.owner = "somchai@team.test"

    def hold(self, reader):
        return reader

    def visible_ids(self, reader, entries):
        if self.visible is not None:
            return set(self.visible)
        return {entry.id for entry in entries}

    def point(self, reader, entry):
        self.point_reads.append(entry.id)
        return self.rights.get(entry.id, ReadRight.ALLOWED)

    def metadata(self, reader, entry):
        self.metadata_reads.append(entry.id)
        return EntryMetadata(entry.owner, None, "public", "public", False)

    def manageable(self, reader, entry):
        return self.metadata(reader, entry).can_manage

    def agent_grants(self, agent):
        return AgentActGrants(False, False, int(self.shared), 0)

    def owner_email(self, agent):
        return self.owner
