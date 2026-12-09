"""SQL storage for Knowledge writes, retaining the rows loaded by the request."""

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields

from sqlalchemy import or_, select

from app.business.access import WorkspaceCredentials
from app.business.knowledge_writes import EntryPatch, EntryRecordTarget, NewEntry
from app.business.owned_changes import EntryChange, EntryChangeRecording
from app.infrastructure.postgres.access_identity import _role_for_email, verify_workspace_access
from app.infrastructure.postgres.access_resources import resolve_principal
from app.infrastructure.postgres.conversations import _scope_state, open_read_scope
from app.infrastructure.postgres.knowledge import (PostgresKnowledgeAccess, _entry, active_entry_row, active_key_row)
from app.models import KnowledgeBody, KnowledgeEntry, KnowledgeFolder, Workspace


@dataclass(frozen=True)
class _RestWorkspace:
    row: Workspace


@dataclass(frozen=True)
class _BotWorkspace:
    current_id: Callable[[], str]


_write_workspace: ContextVar[_RestWorkspace | _BotWorkspace | None] = ContextVar("knowledge_write_workspace")


@contextmanager
def open_knowledge_write_scope(db, workspace=None, *, bot_workspace=None):
    if workspace is not None:
        loaded, workspace_id = _RestWorkspace(workspace), workspace.id
    elif bot_workspace is not None:
        loaded, workspace_id = _BotWorkspace(bot_workspace), bot_workspace()
    else:
        loaded, workspace_id = None, None
    token = _write_workspace.set(loaded)
    try:
        with open_read_scope(db, workspace_id):
            yield
    finally:
        _write_workspace.reset(token)


def _store():
    return _scope_state.get().store


def _under(column, path):
    return or_(column == path, column.startswith(path + "/", autoescape=True))


class _HeldEntry:
    def __init__(self, row: KnowledgeEntry):
        self.row = row

    @property
    def workspace_id(self):
        return str(self.row.workspace_id)

    def read(self):
        return _entry(self.row)

    def stage(self, change: EntryPatch):
        for field in fields(change):
            value = getattr(change, field.name)
            if value is not None:
                setattr(self.row, field.name, value)


class _FolderBranch:
    def __init__(self, rows, db):
        self.rows = rows
        self.db = db

    @property
    def paths(self):
        return [row.path for row in self.rows]

    def remove(self):
        for row in self.rows:
            self.db.delete(row)


class PostgresKnowledgeFolders:
    def exists(self, path):
        store = _store()
        return store.db.get(KnowledgeFolder, (store.workspace_id, path)) is not None

    def paths(self):
        store = _store()
        return store.db.scalars(select(KnowledgeFolder.path).where(KnowledgeFolder.workspace_id == store.workspace_id))

    def lock_workspace(self):
        store = _store()
        store.db.execute(select(Workspace).where(Workspace.id == store.workspace_id).with_for_update()).scalar_one()

    def add(self, path):
        store = _store()
        store.db.add(KnowledgeFolder(workspace_id=store.workspace_id, path=path))

    def branch(self, path):
        store = _store()
        rows = store.db.scalars(select(KnowledgeFolder).where(
            KnowledgeFolder.workspace_id == store.workspace_id, _under(KnowledgeFolder.path, path),
        )).all()
        return _FolderBranch(rows, store.db)


class PostgresKnowledgeEntryWrites:
    def active(self, entry_id):
        row = active_entry_row(_store().db, entry_id)
        return _HeldEntry(row) if row is not None else None

    def local(self, entry_id):
        store = _store()
        row = store.db.execute(select(KnowledgeEntry).where(
            KnowledgeEntry.id == entry_id, KnowledgeEntry.workspace_id == store.workspace_id,
        )).scalar_one_or_none()
        return _HeldEntry(row) if row is not None else None

    def named(self, key):
        store = _store()
        row = active_key_row(store.db, store.workspace_id, key)
        return _HeldEntry(row) if row is not None else None

    def slug_taken(self, slug, exclude_id):
        store = _store()
        query = select(KnowledgeEntry.id).where(
            KnowledgeEntry.workspace_id == store.workspace_id, KnowledgeEntry.slug == slug,
        )
        if exclude_id:
            query = query.where(KnowledgeEntry.id != exclude_id)
        return store.db.execute(query.limit(1)).scalar_one_or_none() is not None

    def add(self, draft: NewEntry):
        store = _store()
        row = KnowledgeEntry(workspace_id=store.workspace_id,
                             **{field.name: getattr(draft, field.name) for field in fields(draft)})
        store.db.add(row)
        return _HeldEntry(row)

    def flush(self):
        _store().db.flush()

    def write_body(self, entry_id, content):
        db = _store().db
        row = db.get(KnowledgeBody, entry_id)
        if row is None:
            db.add(KnowledgeBody(entry_id=entry_id, content=content))
        else:
            row.content = content
            row.legacy_file_missing = False

    def in_folder(self, path):
        store = _store()
        rows = store.db.scalars(select(KnowledgeEntry).where(
            KnowledgeEntry.workspace_id == store.workspace_id, _under(KnowledgeEntry.folder_path, path),
        )).all()
        return [_HeldEntry(row) for row in rows]

    def live_in_folder(self, path):
        store = _store()
        return len(store.db.scalars(select(KnowledgeEntry.id).where(
            KnowledgeEntry.workspace_id == store.workspace_id, KnowledgeEntry.status == "active",
            _under(KnowledgeEntry.folder_path, path),
        )).all())


class PostgresKnowledgeWriteAccess(PostgresKnowledgeAccess):
    def folder_member(self, credentials: WorkspaceCredentials):
        workspace = _write_workspace.get()
        assert isinstance(workspace, _RestWorkspace)
        return verify_workspace_access(workspace.row, credentials.workspace_credential, credentials.authorization,
                                       db=_store().db, min_role="member")

    def folder_actor(self, credentials: WorkspaceCredentials, agent_name):
        workspace = _write_workspace.get()
        assert isinstance(workspace, _RestWorkspace)
        return resolve_principal(_store().db, workspace.row, credentials.workspace_credential,
                                 credentials.authorization, agent_name=agent_name)

    def owner_role(self, email):
        store = _store()
        workspace = store.db.get(Workspace, store.workspace_id)
        return _role_for_email(store.db, workspace, email) if workspace is not None and email else None

    def recording_target(self, credentials):
        context = _write_workspace.get()
        db = _store().db
        if isinstance(context, _RestWorkspace):
            assert credentials is not None
            workspace = context.row
            token = credentials.workspace_credential
        else:
            assert isinstance(context, _BotWorkspace)
            workspace = db.get(Workspace, str(context.current_id()))
            if workspace is None:
                return None
            token = workspace.password_hash
        allowed = verify_workspace_access(workspace, token, None, db=db, min_role="member")
        return EntryRecordTarget(str(workspace.id), allowed)


class PostgresKnowledgeChangeRecorder:
    def __init__(self, recording: EntryChangeRecording):
        self.recording = recording

    def record(self, workspace_id, change: EntryChange):
        with open_read_scope(_store().db, workspace_id):
            self.recording.record_entry_change(change)
