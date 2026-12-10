"""Knowledge authoring, folder organization and recording of committed changes."""

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from typing import Protocol
from uuid import uuid4

from app.business.access import Principal, WorkspaceCredentials, role_at_least
from app.business.conversations import UnitOfWork
from app.business.files import AgentReader
from app.business.knowledge import AgentActGrants, Entry, EntryMetadata, EntryView, ReadRight, bot_allows
from app.business.owned_changes import EntryChange, EntryChangeKind
from app.business.public_shares import PublicLinkStaging
from app.business.room_names import normalize_visibility


logger = logging.getLogger("app.services.knowledge_write")
_record_logger = logging.getLogger("app.boundary.owned_change_recording")
MAX_CONTENT_SIZE = 1024 * 1024
_DECISION_LOG_PREFIX = "decisions for channel "
DECISION_LOG_DISABLED_MESSAGE = (
    'Decision logs are turned off in this workspace: agents can no longer create or '
    'edit "Decisions for channel ..." knowledge entries. This is expected, not an error. '
    'Do not retry and do not save it under another title; carry on with the task. '
    'The conversation history already keeps what the user confirmed.'
)


class Refused(Exception):
    """A Knowledge write refusal, including the legacy plain folder response."""

    def __init__(self, status: int, message: str, plain: bool = False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.plain = plain


class NulInMarkdown(Refused):
    def __init__(self):
        super().__init__(400, "Knowledge Markdown cannot contain a NUL character (U+0000).")


@dataclass(frozen=True)
class EntryCreation:
    title: str
    content: str
    folder: str = ""
    description: str | None = None
    visibility: str | None = None


@dataclass(frozen=True)
class EntryEdit:
    title: str | None = None
    content: str | None = None
    description: str | None = None
    folder: str | None = None
    visibility: str | None = None

    def empty(self) -> bool:
        return all(getattr(self, field.name) is None for field in fields(self))


@dataclass(frozen=True)
class NewEntry:
    id: str
    slug: str
    folder_path: str
    title: str
    description: str | None
    content_size: int
    created_by: str
    owner: str | None
    visibility: str


@dataclass(frozen=True)
class EntryPatch:
    slug: str | None = None
    folder_path: str | None = None
    title: str | None = None
    description: str | None = None
    visibility: str | None = None
    content_size: int | None = None
    status: str | None = None
    updated_by: str | None = None
    updated_at: datetime | None = None


class HeldEntry(Protocol):
    @property
    def workspace_id(self) -> str: ...

    # [DRIVEN-PORT]: HeldEntry.read()
    def read(self) -> Entry:
        """Concept: an entry row loaded for a write.
        Contract: reads the loaded row as it is now, staged changes included.
        """

    # [DRIVEN-PORT]: HeldEntry.stage(change)
    def stage(self, change: EntryPatch) -> None:
        """Concept: an entry row loaded for a write.
        Contract: stages the fields the change sets on the loaded row, in the caller's session; a field
        left unset is kept.
        """


class FolderBranch(Protocol):
    @property
    def paths(self) -> Iterable[str]: ...

    # [DRIVEN-PORT]: FolderBranch.remove()
    def remove(self) -> None:
        """Concept: a folder path and its descendants in the Workspace.
        Contract: stages removal of the branch's folder rows, in the caller's session.
        Not guaranteed: permission to move an entry in the branch.
        """


class KnowledgeFolders(Protocol):
    # [DRIVEN-PORT]: KnowledgeFolders.exists(path)
    def exists(self, path: str) -> bool:
        """Concept: Workspace folder paths.
        Contract: checks whether the Workspace has a folder at the exact path.
        """

    # [DRIVEN-PORT]: KnowledgeFolders.paths()
    def paths(self) -> Iterable[str]:
        """Concept: Workspace folder paths.
        Contract: supplies the Workspace's folder paths, in no set order.
        """

    # [DRIVEN-PORT]: KnowledgeFolders.lock_workspace()
    def lock_workspace(self) -> None:
        """Concept: Workspace folder paths.
        Contract: locks the Workspace row at the caller's request, until its transaction ends.
        """

    # [DRIVEN-PORT]: KnowledgeFolders.add(path)
    def add(self, path: str) -> None:
        """Concept: Workspace folder paths.
        Contract: stages a folder at the path, in the caller's session.
        """

    # [DRIVEN-PORT]: KnowledgeFolders.branch(path)
    def branch(self, path: str) -> FolderBranch:
        """Concept: Workspace folder paths.
        Contract: selects the path and its descendants in the Workspace, for the caller to read or remove.
        """


class KnowledgeEntryWrites(Protocol):
    # [DRIVEN-PORT]: KnowledgeEntryWrites.active(entry_id)
    def active(self, entry_id: str) -> HeldEntry | None:
        """Concept: entry rows and Markdown.
        Contract: looks up an active entry by its global id, in any Workspace, and holds its row; None when
        there is none.
        """

    # [DRIVEN-PORT]: KnowledgeEntryWrites.local(entry_id)
    def local(self, entry_id: str) -> HeldEntry | None:
        """Concept: entry rows and Markdown.
        Contract: looks up an entry by id within the Workspace, in any status, and holds its row; None when
        there is none.
        """

    # [DRIVEN-PORT]: KnowledgeEntryWrites.named(key)
    def named(self, key: str) -> HeldEntry | None:
        """Concept: entry rows and Markdown.
        Contract: looks up an active entry of the Workspace by id or slug and holds its row; None when
        there is none.
        """

    # [DRIVEN-PORT]: KnowledgeEntryWrites.slug_taken(slug, exclude_id)
    def slug_taken(self, slug: str, exclude_id: str | None) -> bool:
        """Concept: entry rows and Markdown.
        Contract: answers whether an entry of the Workspace has the slug, trashed entries included, leaving
        out the entry under edit.
        Not guaranteed: a free slug staying free before insertion.
        """

    # [DRIVEN-PORT]: KnowledgeEntryWrites.add(draft)
    def add(self, draft: NewEntry) -> HeldEntry:
        """Concept: entry rows and Markdown.
        Contract: stages a new entry row in the Workspace, in the caller's session, and holds it.
        """

    # [DRIVEN-PORT]: KnowledgeEntryWrites.flush()
    def flush(self) -> None:
        """Concept: entry rows and Markdown.
        Contract: flushes the staged writes without committing.
        """

    # [DRIVEN-PORT]: KnowledgeEntryWrites.write_body(entry_id, content)
    def write_body(self, entry_id: str, content: str) -> None:
        """Concept: entry rows and Markdown.
        Contract: stages the entry's Markdown: it inserts the body or replaces it, and clears the legacy
        missing-file marker on replacement.
        """

    # [DRIVEN-PORT]: KnowledgeEntryWrites.in_folder(path)
    def in_folder(self, path: str) -> Iterable[HeldEntry]:
        """Concept: entry rows and Markdown.
        Contract: returns the Workspace's entries at the path or under it, in any status, each held.
        """

    # [DRIVEN-PORT]: KnowledgeEntryWrites.live_in_folder(path)
    def live_in_folder(self, path: str) -> int:
        """Concept: entry rows and Markdown.
        Contract: counts the Workspace's active entries at the path or under it; trash is excluded.
        """


@dataclass(frozen=True)
class EntryRecordTarget:
    workspace_id: str
    allowed: bool


class KnowledgeWriteAccess(Protocol):
    # [DRIVEN-PORT]: KnowledgeWriteAccess.point(reader, entry)
    def point(self, reader: Principal, entry: Entry) -> ReadRight:
        """Concept: point, act, management, membership and event credential facts.
        Contract: supplies the point read right on the entry: denial, access or owner-inherited access.
        Not guaranteed: a right that stays current across requests.
        """

    # [DRIVEN-PORT]: KnowledgeWriteAccess.act(reader, entry)
    def act(self, reader: Principal, entry: Entry) -> ReadRight:
        """Concept: point, act, management, membership and event credential facts.
        Contract: supplies the act right on the entry: denial, access or owner-inherited access.
        Not guaranteed: a right that stays current across requests.
        """

    # [DRIVEN-PORT]: KnowledgeWriteAccess.manageable(reader, entry)
    def manageable(self, reader: Principal, entry: Entry) -> bool:
        """Concept: point, act, management, membership and event credential facts.
        Contract: supplies the visibility management fact: whether the reader may change who sees the
        entry.
        """

    # [DRIVEN-PORT]: KnowledgeWriteAccess.metadata(reader, entry)
    def metadata(self, reader: Principal, entry: Entry) -> EntryMetadata:
        """Concept: point, act, management, membership and event credential facts.
        Contract: supplies the entry's owner, visibility and management fields for the reader.
        """

    # [DRIVEN-PORT]: KnowledgeWriteAccess.agent_grants(agent)
    def agent_grants(self, agent: str) -> AgentActGrants:
        """Concept: point, act, management, membership and event credential facts.
        Contract: supplies the agent's act grants: who may use the agent.
        """

    # [DRIVEN-PORT]: KnowledgeWriteAccess.folder_member(credentials)
    def folder_member(self, credentials: WorkspaceCredentials) -> bool:
        """Concept: point, act, management, membership and event credential facts.
        Contract: answers the membership gate of a REST folder write: whether the request's credentials
        hold the member role or more in the request's Workspace.
        """

    # [DRIVEN-PORT]: KnowledgeWriteAccess.folder_actor(credentials, agent_name)
    def folder_actor(self, credentials: WorkspaceCredentials, agent_name: str | None) -> Principal:
        """Concept: point, act, management, membership and event credential facts.
        Contract: resolves the folder actor from the request's credentials and the named agent, after the
        membership gate.
        """

    # [DRIVEN-PORT]: KnowledgeWriteAccess.owner_role(email)
    def owner_role(self, email: str | None) -> str | None:
        """Concept: point, act, management, membership and event credential facts.
        Contract: reads the owner's role in the Workspace, for a bot that needs to make a folder; None for
        no email or no role.
        """

    # [DRIVEN-PORT]: KnowledgeWriteAccess.recording_target(credentials)
    def recording_target(self, credentials: WorkspaceCredentials | None) -> EntryRecordTarget | None:
        """Concept: point, act, management, membership and event credential facts.
        Contract: reads the event-credential fact after the state commit: the Workspace to record in and
        whether its event credential is allowed. A REST write uses the request's Workspace credential
        without the bearer; a bot write reads its current Workspace and shared credential at that point,
        and returns None when that Workspace is missing.
        """


class KnowledgeChangeRecorder(Protocol):
    # [DRIVEN-PORT]: KnowledgeChangeRecorder.record(workspace_id, change)
    def record(self, workspace_id: str, change: EntryChange) -> None:
        """Concept: committed entry or folder changes.
        Contract: calls EntryChangeRecording on the same session to stage and commit the event. The error
        propagates when this recording fails.
        Not guaranteed: delivery to a live subscriber.
        """


@dataclass(frozen=True)
class FolderMove:
    path: str
    count: int


@dataclass(frozen=True)
class BotEntryChanged:
    kind: EntryChangeKind
    entry: Entry


class KnowledgeWritePort(Protocol):
    """The Knowledge writes. They write on the caller's session. The decision-log rule applies to create
    and edit, a rename into a decision-log title included; delete and restore use the ordinary act rule.
    A shared bot writes without the access it inherits from its owner, a policy held for the whole
    operation. Folder writes take the Workspace lock; each restored ancestor folder is made as a new
    folder is. After the state commit, the event credential is checked: a refused credential is logged
    and the record skipped, and an accepted event commits separately. Edit, delete and restore build the
    event from the row read after the state commit. A bot's write reads its receipt before recording; a
    REST write after.
    """

    # [DRIVING-PORT]: KnowledgeWritePort.locate_active(key)
    def locate_active(self, key: str) -> HeldEntry | None:
        """Use case: K1.1.
        Concept: a Knowledge entry located for a write.
        Contract: returns the active entry with the global id, in any Workspace, held for the write, or
        None. REST update and delete locate it before resolving the Workspace.
        """

    # [DRIVING-PORT]: KnowledgeWritePort.locate_local(key)
    def locate_local(self, key: str) -> HeldEntry | None:
        """Use case: K1.2.
        Concept: a Knowledge entry located for a write.
        Contract: returns the entry with the id within the authorised Workspace, in any status, held for
        the write, or None. REST restore uses it.
        """

    # [DRIVING-PORT]: KnowledgeWritePort.create_entry(workspace_id, viewer, credentials, draft, source)
    def create_entry(self, workspace_id: str, viewer: Principal, credentials: WorkspaceCredentials,
                     draft: EntryCreation, source: str) -> EntryView:
        """Use case: K1.1.
        Concept: a new Knowledge entry.
        Contract: on the caller's session, commits the entry details and Markdown in one transaction under
        a unique slug, then records the change's event in its own commit when the event credential allows
        it. It returns the entry with its access metadata. It refuses content that is too large or holds a
        NUL, a decision-log title from an agent (403) and a folder that does not exist (404).
        Not guaranteed: the event; when the record fails after the commit, the error propagates although
        the change is saved.
        """

    # [DRIVING-PORT]: KnowledgeWritePort.edit_entry(workspace_id, viewer, credentials, entry, draft, source)
    def edit_entry(self, workspace_id: str, viewer: Principal, credentials: WorkspaceCredentials,
                   entry: HeldEntry, draft: EntryEdit, source: str) -> EntryView:
        """Use case: K1.1.
        Concept: an edit of a Knowledge entry.
        Contract: on the caller's session, commits the given changes (visibility, folder, title with a new
        unique slug, description, Markdown) in one transaction, then records the event as `create_entry`
        does. It refuses an entry of another Workspace (404), a caller without the act right (403), a
        visibility change by a caller who may not manage the entry (403), an invalid visibility (400), a
        decision-log title from an agent (403) and a folder that does not exist (404).
        Not guaranteed: the event, as for `create_entry`.
        """

    # [DRIVING-PORT]: KnowledgeWritePort.delete_entry(workspace_id, viewer, credentials, entry)
    def delete_entry(self, workspace_id: str, viewer: Principal, credentials: WorkspaceCredentials,
                     entry: HeldEntry) -> None:
        """Use case: K1.2.
        Concept: a Knowledge entry moved to the trash.
        Contract: on the caller's session, marks the entry deleted and stages Sharing's public-link
        revocation in the same transaction, commits, then records the event. The entry keeps its slug in
        the trash. It refuses an entry of another Workspace (404) and a caller without the act right (403).
        Not guaranteed: the event, as for `create_entry`.
        """

    # [DRIVING-PORT]: KnowledgeWritePort.restore_entry(workspace_id, viewer, credentials, entry, source)
    def restore_entry(self, workspace_id: str, viewer: Principal, credentials: WorkspaceCredentials,
                      entry: HeldEntry, source: str) -> EntryView:
        """Use case: K1.2.
        Concept: a Knowledge entry restored from the trash.
        Contract: on the caller's session, recreates each missing ancestor folder, marks the entry active
        and commits, then records the event. A refusal rolls back. It refuses an entry of another Workspace
        or one that is not in the trash (404) and a caller without the act right (403).
        Not guaranteed: the event, as for `create_entry`.
        """

    # [DRIVING-PORT]: KnowledgeWritePort.create_folder(credentials, path)
    def create_folder(self, credentials: WorkspaceCredentials, path: str) -> str:
        """Use case: K1.3.
        Concept: a Knowledge folder.
        Contract: takes the Workspace lock, adds the folder when it does not exist and commits; returns its
        path. It records no event. It refuses a caller who is not a Workspace member (403), an empty or
        invalid path (400) and a parent folder that does not exist (404).
        """

    # [DRIVING-PORT]: KnowledgeWritePort.rename_folder(credentials, agent_name, path, new_path, source)
    def rename_folder(self, credentials: WorkspaceCredentials, agent_name: str | None,
                      path: str, new_path: str, source: str) -> FolderMove:
        """Use case: K1.3.
        Concept: a Knowledge folder renamed or moved.
        Contract: takes the Workspace lock, moves the folder with its descendants and their entries,
        trashed ones included, commits, then records the event with the count of active entries. An
        unchanged rename commits nothing and records no event. A refusal rolls back. It refuses a caller
        who is not a member (403), a folder that does not exist (404), an empty name or a move into itself
        (400), a name another folder has (409) and an active entry the caller may not act on (403).
        Not guaranteed: the event, as for `create_entry`.
        """

    # [DRIVING-PORT]: KnowledgeWritePort.delete_folder(credentials, path, source)
    def delete_folder(self, credentials: WorkspaceCredentials, path: str, source: str) -> str:
        """Use case: K1.3.
        Concept: a Knowledge folder deleted.
        Contract: takes the Workspace lock, removes the folder with its descendants, commits, then records
        the event; returns the folder's path. A refusal rolls back. It refuses a caller who is not a member
        (403), a folder that does not exist (404) and a folder that still has active entries (409).
        Not guaranteed: the event, as for `create_entry`.
        """

    # [DRIVING-PORT]: KnowledgeWritePort.bot_create(workspace_id, bot, title, content, folder, description, make_folders)
    def bot_create(self, workspace_id: str, bot: AgentReader, title: str, content: str | None,
                   folder: str, description: str | None, make_folders: bool) -> BotEntryChanged:
        """Use case: K1.1.
        Concept: a Knowledge entry a bot writes with its tool.
        Contract: on the caller's session, creates the entry as the bot and commits, then records the event
        with the shared Workspace credential. With `make_folders` it makes a missing folder, only when the
        bot's owner has a Workspace role of member or higher. The decision-log rule applies.
        Not guaranteed: the event, as for `create_entry`.
        """

    # [DRIVING-PORT]: KnowledgeWritePort.bot_edit(workspace_id, bot, key, draft, make_folders)
    def bot_edit(self, workspace_id: str, bot: AgentReader, key: object,
                 draft: EntryEdit, make_folders: bool) -> BotEntryChanged:
        """Use case: K1.1.
        Concept: a Knowledge entry a bot edits with its tool.
        Contract: on the caller's session, resolves an active id or slug in the Workspace, checks read
        before act with the bot's rights (a shared bot without its owner's), reads act again after folder
        preparation, commits the edit, then records the event. The decision-log rule applies.
        Not guaranteed: the event, as for `create_entry`.
        """

    # [DRIVING-PORT]: KnowledgeWritePort.bot_delete(workspace_id, bot, key)
    def bot_delete(self, workspace_id: str, bot: AgentReader, key: object) -> BotEntryChanged:
        """Use case: K1.2.
        Concept: a Knowledge entry a bot moves to the trash with its tool.
        Contract: on the caller's session, resolves an active id or slug in the Workspace, checks read
        before act with the bot's rights, marks the entry deleted with its public links revoked, commits,
        then records the event.
        Not guaranteed: the event, as for `create_entry`.
        """


def folder_path(value: str) -> str:
    path = value.strip().strip("/")
    names = path.split("/") if path else ()
    if (len(path) > 500 or any(not name.strip() or name in (".", "..") or name != name.strip() for name in names)
            or "\\" in path or any(ord(char) < 32 for char in path)):
        raise Refused(400, "Choose a folder path without empty names, '.' or '..'.", plain=True)
    return path


def slugify(title: str) -> str:
    slug = re.sub(r"[^\w\s-]", "", title.lower())
    slug = re.sub(r"[\s_]+", "-", slug).strip("-")
    return slug[:80] or "untitled"


def _owner_for(viewer: Principal, source: str) -> str | None:
    if viewer.kind == "human" and viewer.email:
        return f"human:{viewer.email}"
    if viewer.kind == "agent":
        return f"openagents:{viewer.agent_name}"
    return source.strip() or None


def _content_size(content: str) -> int:
    if "\x00" in content:
        raise NulInMarkdown()
    size = len(content.encode("utf-8"))
    if size > MAX_CONTENT_SIZE:
        raise Refused(400, f"Content too large (max {MAX_CONTENT_SIZE // 1024}KB)")
    return size


def _check_title(workspace_id: str, viewer: Principal, source: str, *titles: str | None) -> None:
    if viewer.kind == "human" and not source.strip().startswith("openagents:"):
        return
    if any(title and title.strip().lower().startswith(_DECISION_LOG_PREFIX) for title in titles):
        logger.info("Refused decision-log write in workspace %s from %s", workspace_id, source)
        raise Refused(403, DECISION_LOG_DISABLED_MESSAGE)


def _entry_event(kind: EntryChangeKind, source: str, entry: Entry) -> EntryChange:
    payload = {"entry_id": entry.id, "slug": entry.slug}
    if kind is not EntryChangeKind.DELETED:
        payload["title"] = entry.title
    return EntryChange(type=kind, source=source, payload=payload)


class KnowledgeWrites:
    """Apply Knowledge rules using the caller's existing unit of work."""

    def __init__(self, work: UnitOfWork, entries: KnowledgeEntryWrites, folders: KnowledgeFolders,
                 access: KnowledgeWriteAccess, sharing: PublicLinkStaging, recorder: KnowledgeChangeRecorder):
        self.work = work
        self.entries = entries
        self.folders = folders
        self.access = access
        self.sharing = sharing
        self.recorder = recorder

    def locate_active(self, key):
        return self.entries.active(key)

    def locate_local(self, key):
        return self.entries.local(key)

    def _commit(self):
        self.work.write()
        self.work.commit()

    def record_entry_change(self, credentials: WorkspaceCredentials | None, change: EntryChange) -> None:
        target = self.access.recording_target(credentials)
        if target is None:
            return
        if not target.allowed:
            _record_logger.warning("Rejected change record for workspace %s", target.workspace_id)
            return
        self.recorder.record(target.workspace_id, change)

    def _view(self, held: HeldEntry, viewer: Principal) -> EntryView:
        entry = held.read()
        return EntryView(entry, self.access.metadata(viewer, entry))

    def _require_folder(self, value: str) -> str:
        path = folder_path(value)
        if path and not self.folders.exists(path):
            raise Refused(404, "Knowledge folder not found", plain=True)
        return path

    def _folder_named(self, path: str) -> str | None:
        if not path:
            return None
        if self.folders.exists(path):
            return path
        folded = path.casefold()
        return next((existing for existing in self.folders.paths() if existing.casefold() == folded), None)

    def _existing_folder(self, value: str) -> str:
        found = self._folder_named(folder_path(value))
        if not found:
            raise Refused(404, "Knowledge folder not found")
        return found

    def _make_folder(self, value: str) -> str:
        path = folder_path(value)
        if not path:
            raise Refused(400, "Enter a folder name", plain=True)
        self._require_folder(path.rpartition("/")[0])
        self.folders.lock_workspace()
        if not self.folders.exists(path):
            self.folders.add(path)
            self.entries.flush()
        return path

    def _unique_slug(self, title: str, exclude_id: str | None = None) -> str:
        base = slugify(title)
        slug = base
        suffix = 1
        while self.entries.slug_taken(slug, exclude_id):
            suffix += 1
            slug = f"{base}-{suffix}"
        return slug

    def _create(self, workspace_id: str, viewer: Principal, draft: EntryCreation, source: str):
        size = _content_size(draft.content)
        _check_title(workspace_id, viewer, source, draft.title)
        path = self._require_folder(draft.folder)
        slug = self._unique_slug(draft.title)
        visibility = normalize_visibility(draft.visibility)
        if visibility not in ("private", "public"):
            visibility = "public" if viewer.machine else "private"
        draft_id = str(uuid4())
        held = self.entries.add(NewEntry(
            draft_id, slug, path, draft.title, draft.description, size, source, _owner_for(viewer, source), visibility,
        ))
        self.entries.flush()
        self.entries.write_body(draft_id, draft.content)
        self._commit()
        change = EntryChange(type=EntryChangeKind.CREATED, source=source,
                             payload={"entry_id": draft_id, "slug": slug, "title": draft.title})
        return held, change

    def _read_action(self, viewer: Principal, entry: Entry) -> bool:
        return self.access.act(viewer, entry) is not ReadRight.DENIED

    @staticmethod
    def _require_action(entry: Entry, may_act: Callable[[Entry], bool]) -> None:
        if not may_act(entry):
            raise Refused(403, "No access to this knowledge entry")

    def _edit(self, workspace_id: str, viewer: Principal, held: HeldEntry, draft: EntryEdit, source: str,
              may_act: Callable[[Entry], bool]) -> EntryChange:
        entry = held.read()
        self._require_action(entry, may_act)
        _check_title(workspace_id, viewer, source, entry.title, draft.title)
        size = _content_size(draft.content) if draft.content is not None else None
        if draft.visibility is not None:
            visibility = normalize_visibility(draft.visibility)
            if visibility not in ("private", "public"):
                raise Refused(400, "visibility must be 'private' or 'public'")
            if not self.access.manageable(viewer, entry):
                raise Refused(403, "Only the entry's owner or an admin can change who sees it")
            held.stage(EntryPatch(visibility=visibility))
        if draft.folder is not None:
            held.stage(EntryPatch(folder_path=self._require_folder(draft.folder)))
        if draft.title is not None and draft.title != entry.title:
            held.stage(EntryPatch(slug=self._unique_slug(draft.title, entry.id), title=draft.title))
        if draft.description is not None:
            held.stage(EntryPatch(description=draft.description))
        if draft.content is not None:
            self.entries.write_body(entry.id, draft.content)
        held.stage(EntryPatch(content_size=size, updated_by=source, updated_at=datetime.now(timezone.utc)))
        self._commit()
        return _entry_event(EntryChangeKind.UPDATED, source, held.read())

    def _delete(self, held: HeldEntry, source: str, may_act: Callable[[Entry], bool]) -> EntryChange:
        entry = held.read()
        self._require_action(entry, may_act)
        held.stage(EntryPatch(status="deleted", updated_by=source, updated_at=datetime.now(timezone.utc)))
        self.sharing.stage_revocation("knowledge", [entry.id])
        self._commit()
        return _entry_event(EntryChangeKind.DELETED, source, held.read())

    def _require_local(self, workspace_id: str, entry: HeldEntry) -> None:
        if entry.workspace_id != workspace_id:
            raise Refused(404, "Knowledge entry not found")

    def create_entry(self, workspace_id, viewer, credentials, draft, source):
        held, change = self._create(workspace_id, viewer, draft, source)
        self.record_entry_change(credentials, change)
        return self._view(held, viewer)

    def edit_entry(self, workspace_id, viewer, credentials, entry, draft, source):
        self._require_local(workspace_id, entry)
        change = self._edit(workspace_id, viewer, entry, draft, source,
                            lambda value: self._read_action(viewer, value))
        self.record_entry_change(credentials, change)
        return self._view(entry, viewer)

    def delete_entry(self, workspace_id, viewer, credentials, entry):
        self._require_local(workspace_id, entry)
        change = self._delete(entry, "human:user", lambda value: self._read_action(viewer, value))
        self.record_entry_change(credentials, change)

    def restore_entry(self, workspace_id, viewer, credentials, entry, source):
        self._require_local(workspace_id, entry)
        stored = entry.read()
        try:
            if stored.status != "deleted":
                raise Refused(404, "Knowledge entry not in the trash")
            self._require_action(stored, lambda value: self._read_action(viewer, value))
            parts = [part for part in (stored.folder_path or "").split("/") if part]
            for index in range(len(parts)):
                self._make_folder("/".join(parts[:index + 1]))
        except Refused:
            self.work.rollback()
            raise
        entry.stage(EntryPatch(status="active", updated_by=source, updated_at=datetime.now(timezone.utc)))
        self._commit()
        self.record_entry_change(credentials, _entry_event(EntryChangeKind.RESTORED, source, entry.read()))
        return self._view(entry, viewer)

    def _require_member(self, credentials: WorkspaceCredentials, *, create: bool = False) -> None:
        if not self.access.folder_member(credentials):
            action = "create" if create else "change"
            raise Refused(403, f"Only workspace members can {action} folders", plain=create)

    def create_folder(self, credentials, path):
        self._require_member(credentials, create=True)
        created = self._make_folder(path)
        self._commit()
        return created

    def rename_folder(self, credentials, agent_name, path, new_path, source):
        self._require_member(credentials)
        viewer = self.access.folder_actor(credentials, agent_name)
        try:
            old = self._existing_folder(path)
            new = folder_path(new_path)
            if not new:
                raise Refused(400, "Enter a folder name")
            if new == old:
                return FolderMove(new, 0)
            if new.casefold().startswith(old.casefold() + "/"):
                raise Refused(400, "A folder cannot move into itself")
            self.folders.lock_workspace()
            taken = self._folder_named(new)
            if taken and taken.casefold() != old.casefold():
                raise Refused(409, f'A folder named "{taken}" already exists')
            self._require_folder(new.rpartition("/")[0])
            children = list(self.entries.in_folder(old))
            stored = [(held, held.read()) for held in children]
            blocked = sum(value.status == "active" and not self._read_action(viewer, value) for _, value in stored)
            if blocked:
                raise Refused(403, f"You cannot change {blocked} of the entries in this folder")
        except Refused:
            self.work.rollback()
            raise
        branch = self.folders.branch(old)
        moved = [new + path[len(old):] for path in branch.paths]
        branch.remove()
        self.entries.flush()
        for moved_path in moved:
            self.folders.add(moved_path)
        for held, value in stored:
            held.stage(EntryPatch(folder_path=new + value.folder_path[len(old):]))
        self._commit()
        count = sum(held.read().status == "active" for held in children)
        event = EntryChange(type=EntryChangeKind.FOLDER_RENAMED, source=source,
                            payload={"path": old, "new_path": new, "count": count})
        self.record_entry_change(credentials, event)
        return FolderMove(new, count)

    def delete_folder(self, credentials, path, source):
        self._require_member(credentials)
        try:
            old = self._existing_folder(path)
            self.folders.lock_workspace()
            live = self.entries.live_in_folder(old)
            if live:
                raise Refused(409, f"The folder is not empty: it has {live} entries. Delete or move them first.")
        except Refused:
            self.work.rollback()
            raise
        self.folders.branch(old).remove()
        self._commit()
        self.record_entry_change(credentials, EntryChange(type=EntryChangeKind.FOLDER_DELETED, source=source,
                                                          payload={"path": old}))
        return old

    def _bot_folder(self, bot: AgentReader, value: str | None, create: bool) -> str | None:
        if value is None:
            return None
        path = folder_path(value)
        found = self._folder_named(path)
        if not path or found:
            return found or ""
        if not create:
            raise Refused(404, f'Knowledge folder not found: "{path}". Call again with create_folder true to make it.')
        if not role_at_least(self.access.owner_role(bot.owner_email), "member"):
            raise Refused(403, "Only a member of the team may make folders, and your owner is not one. "
                               "Use a folder that exists.")
        made = ""
        for part in path.split("/"):
            want = f"{made}/{part}" if made else part
            made = self._folder_named(want) or self._make_folder(want)
        return made

    def _bot(self, workspace_id: str, bot: AgentReader):
        owner = (bot.owner_email or "").strip().lower() or None
        viewer = Principal("agent", agent_name=bot.agent_name, owner_email=owner, workspace_id=workspace_id)
        shared = self.access.agent_grants(bot.agent_name).shared
        return viewer, shared

    def _bot_read(self, viewer: Principal, shared: bool, key: object) -> HeldEntry:
        held = self.entries.named(key.strip().removeprefix("@knowledge:")) if isinstance(key, str) and key.strip() else None
        if held is None or not bot_allows(self.access.point(viewer, held.read()), shared):
            raise Refused(404, "No entry with that id that you may read.")
        return held

    def bot_create(self, workspace_id, bot, title, content, folder, description, make_folders):
        viewer, _ = self._bot(workspace_id, bot)
        if not title or content is None:
            raise Refused(400, "Give the entry a title and its content.")
        source = f"openagents:{bot.agent_name}"
        try:
            path = self._bot_folder(bot, folder, make_folders)
            held, change = self._create(workspace_id, viewer, EntryCreation(title, content, path, description, "public"),
                                        source)
        except Refused as exc:
            self.work.rollback()
            raise _bot_refusal(exc)
        answer = BotEntryChanged(change.type, held.read())
        self.record_entry_change(None, change)
        return answer

    def bot_edit(self, workspace_id, bot, key, draft, make_folders):
        viewer, shared = self._bot(workspace_id, bot)
        held = self._bot_read(viewer, shared, key)
        if draft.empty():
            raise Refused(400, "Nothing to change: give a title, content, description or folder.")
        source = f"openagents:{bot.agent_name}"

        def may_act(entry):
            return bot_allows(self.access.act(viewer, entry), shared)

        try:
            if draft.folder:
                self._require_action(held.read(), may_act)
            path = self._bot_folder(bot, draft.folder, make_folders)
            change = self._edit(workspace_id, viewer, held,
                                EntryEdit(draft.title, draft.content, draft.description, path), source, may_act)
        except Refused as exc:
            self.work.rollback()
            raise _bot_refusal(exc)
        answer = BotEntryChanged(change.type, held.read())
        self.record_entry_change(None, change)
        return answer

    def bot_delete(self, workspace_id, bot, key):
        viewer, shared = self._bot(workspace_id, bot)
        held = self._bot_read(viewer, shared, key)
        source = f"openagents:{bot.agent_name}"
        try:
            change = self._delete(held, source, lambda value: bot_allows(self.access.act(viewer, value), shared))
        except Refused as exc:
            self.work.rollback()
            raise _bot_refusal(exc)
        answer = BotEntryChanged(change.type, held.read())
        self.record_entry_change(None, change)
        return answer


def _bot_refusal(error: Refused) -> Refused:
    if isinstance(error, NulInMarkdown):
        return error
    return Refused(error.status, f"Refused: {error.message}")
