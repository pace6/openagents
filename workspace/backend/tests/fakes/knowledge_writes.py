"""Knowledge write ports backed by in-memory entry and folder state."""

from contextlib import nullcontext
from dataclasses import dataclass, fields, replace
from unittest.mock import Mock

import pytest

from app.business.knowledge import Entry, EntryMetadata, ReadRight
from app.business.knowledge_writes import EntryRecordTarget, KnowledgeWritePort
from tests.fakes.knowledge import MemoryKnowledgeAccess, entry


@dataclass
class Held:
    value: Entry

    @property
    def workspace_id(self):
        return self.value.workspace_id

    def read(self):
        return self.value

    def stage(self, patch):
        self.value = replace(self.value, **{
            field.name: getattr(patch, field.name)
            for field in fields(patch) if getattr(patch, field.name) is not None
        })


class MemoryKnowledgeEntryWrites:
    def __init__(self, entries):
        self.held = {value.id: Held(value) for value in entries}
        self.bodies = {}
        self.flushes = 0

    def active(self, key):
        held = self.held.get(key)
        return held if held and held.read().status == "active" else None

    def local(self, key):
        return self.held.get(key)

    def named(self, key):
        return self.active(key) or next((held for held in self.held.values()
                                         if held.read().status == "active" and held.read().slug == key), None)

    def slug_taken(self, slug, exclude_id):
        return any(held.read().slug == slug and key != exclude_id for key, held in self.held.items())

    def add(self, draft):
        held = Held(replace(entry(draft.id, slug=draft.slug, title=draft.title),
                            folder_path=draft.folder_path, description=draft.description,
                            content_size=draft.content_size, created_by=draft.created_by,
                            owner=draft.owner, visibility=draft.visibility))
        self.held[draft.id] = held
        return held

    def flush(self):
        self.flushes += 1

    def write_body(self, key, body):
        self.bodies[key] = body

    def in_folder(self, path):
        return [held for held in self.held.values() if inside(held.read().folder_path, path)]

    def live_in_folder(self, path):
        return sum(held.read().status == "active" for held in self.in_folder(path))


def inside(value, path):
    return value == path or (value or "").startswith(path + "/")


@dataclass
class MemoryFolderBranch:
    folders: set
    paths: tuple

    def remove(self):
        self.folders.difference_update(self.paths)


class MemoryKnowledgeFolders:
    def __init__(self, paths):
        self.saved = set(paths)

    def exists(self, path):
        return path in self.saved

    def paths(self):
        return sorted(self.saved)

    def lock_workspace(self):
        pass

    def add(self, path):
        self.saved.add(path)

    def branch(self, path):
        return MemoryFolderBranch(self.saved, tuple(value for value in self.paths() if inside(value, path)))


class MemoryKnowledgeWriteAccess(MemoryKnowledgeAccess):
    def __init__(self, actor, *, point=None, act=None, shared=False, member=True, owner_role="member"):
        super().__init__(rights=point, shared=shared)
        self.actor = actor
        self.actions = act or {}
        self.member = member
        self.role = owner_role

    def act(self, reader, entry):
        return self.actions.get(entry.id, ReadRight.ALLOWED)

    def metadata(self, reader, entry):
        return EntryMetadata(entry.owner, None, entry.visibility, entry.visibility, reader.machine)

    def folder_member(self, credentials):
        return self.member

    def folder_actor(self, credentials, agent_name):
        return self.actor

    def owner_role(self, email):
        return self.role

    def recording_target(self, credentials):
        return EntryRecordTarget("knowledge-workspace", True)


class MemoryKnowledgeWork:
    def __init__(self, entries, folders):
        self.entries = entries
        self.folders = folders
        self.commits = 0
        self.rollbacks = 0
        self._remember()
        self.writing = False

    def _remember(self):
        self.committed_entries = {key: held.read() for key, held in self.entries.held.items()}
        self.committed_bodies = dict(self.entries.bodies)
        self.committed_folders = set(self.folders.saved)

    def write(self):
        self.writing = True

    def commit(self):
        assert self.writing
        self.commits += 1
        self._remember()
        self.writing = False

    def rollback(self):
        self.entries.held = {key: Held(value) for key, value in self.committed_entries.items()}
        self.entries.bodies = dict(self.committed_bodies)
        self.folders.saved = set(self.committed_folders)
        self.rollbacks += 1
        self.writing = False


class MemoryKnowledgeEffects:
    def __init__(self):
        self.changes = []
        self.revocations = []

    def record(self, workspace_id, change):
        self.changes.append(change)

    def stage_revocation(self, kind, ids):
        self.revocations.append((kind, tuple(ids)))


@pytest.fixture
def knowledge_write_port(client, monkeypatch):
    from app.boundary import knowledge
    from app.config import config

    monkeypatch.setattr(config, "WORKSPACE_SESSION_SECRET", "knowledge-write-test-secret-at-least-32-bytes")
    port = Mock(spec=KnowledgeWritePort)
    previous = knowledge._writes, knowledge._open_write_scope
    knowledge.bind_knowledge_writes(port, lambda *_args, **_kwargs: nullcontext())
    try:
        yield port
    finally:
        knowledge.bind_knowledge_writes(*previous)
