"""Files publications: a web project and a live preview, each one file record that holds its content.

A web project's content is its bundle; a live preview's content is the URL it shows and its
title. The publication decisions are made here: which record an update acts on and who may update
it, the refusal order, what a bundle may hold, the room a new publication goes into, its owner and
who sees it, the name it is stored under, who may open a web project's preview and its assets, and
each commit point. FileRecords finds, locks and stages the record, FileContent stores, reads and
drops the content, FileAccess answers the read and act rights, PublicationRooms gives the facts of a
room or a one-to-one chat, PreviewTickets keeps a web project preview's tickets and the facts that
rebuild a ticket's reader, and UrlSplitter splits a live preview's URL into its parts.

A publication runs on a worker thread, off the event loop: its storage save and its drops are
waits on that thread (FileContent.store_now, FileContent.drop_now). Boundary records the upload
event after the operation returns.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import uuid
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from app.business.conversations import UnitOfWork
from app.business.file_writes import FileRecords, FileWriter, NewFile, label_of, owner_for
from app.business.files import (
    FileAccess, FileContent, FileReader, FileRejected, HeldReader, StoredFile, reader_of,
)
from app.business.owned_changes import FileChange, FileChangeKind
from app.business.shared_facts import Access, Rooms

PROJECT_TYPE = "application/vnd.openagents.web-project+zip"
PROJECT_SUFFIX = ".webproject.zip"
LIVE_PREVIEW_TYPE = "application/vnd.openagents.live-preview+json"
LIVE_PREVIEW_SUFFIX = ".livepreview.json"
MAX_PREVIEW_URL = 2048
LOOPBACK = {"localhost", "127.0.0.1", "::1", "[::1]"}
MANIFEST = "__openagents_project__.json"
MAX_BUNDLE_BYTES = 25 * 1024 * 1024
MAX_BUNDLE_FILES = 500
PREVIEW_TICKET_SECONDS = 3600
BUNDLE_UNAVAILABLE = "Project bundle is unavailable or invalid."
PREVIEW_UNAVAILABLE = "Preview expired or unavailable. Refresh the preview to continue."
_MISSING = {PROJECT_TYPE: "Project not available.", LIVE_PREVIEW_TYPE: "Live preview not available."}


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def project_revision(record: StoredFile) -> str:
    """A web project's revision: it names the stored bundle, so each update gives a new one."""
    return hashlib.sha256(record.storage_key.encode()).hexdigest()[:24]


def valid_project_path(path) -> bool:
    """A path a bundle may hold: relative, at most 512 characters, no hidden or dependency folder,
    none of \\ : % ? # or a control character, and not the manifest's name."""
    if not isinstance(path, str):
        return False
    parts = path.split("/")
    return (bool(path) and len(path) <= 512
            and all(p and not p.startswith(".") and p not in ("node_modules", "__pycache__") for p in parts)
            and not any(c in path for c in "\\:%?#\x00") and not any(ord(c) < 32 for c in path)
            and path != MANIFEST)


@dataclass(frozen=True)
class BundleFile:
    """One file of a web project publish, its content in base64."""

    path: str
    content_base64: str


def build_bundle(entrypoint: str, files: Sequence[BundleFile]) -> bytes:
    """A web project's bundle: its files and a manifest naming the entry page. Refused as
    "invalid", in order: an entry page that is not a valid HTML path; a path that is not valid or
    is given twice; content that is not base64; more than 25 MB of files; an entry page not given."""
    if not valid_project_path(entrypoint) or not entrypoint.lower().endswith((".html", ".htm")):
        raise FileRejected("invalid", "Choose an HTML entry page inside the project.")
    out = io.BytesIO()
    total = 0
    paths = set()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        for file in files:
            if not valid_project_path(file.path) or file.path in paths:
                raise FileRejected("invalid", "Project paths must be unique, relative, and exclude hidden files "
                                              "and dependency folders.")
            try:
                data = base64.b64decode(file.content_base64, validate=True)
            except Exception:
                raise FileRejected("invalid", "Invalid file content.")
            total += len(data)
            if total > MAX_BUNDLE_BYTES:
                raise FileRejected("invalid", "Projects may contain up to 25 MB of files.")
            archive.writestr(file.path, data)
            paths.add(file.path)
        if entrypoint not in paths:
            raise FileRejected("invalid", "The entry page was not included in the project.")
        archive.writestr(MANIFEST, json.dumps({"entrypoint": entrypoint, "files": sorted(paths)}))
    return out.getvalue()


@dataclass
class Bundle:
    """An opened bundle: its archive, and its manifest's entry page and files."""

    archive: zipfile.ZipFile
    entrypoint: str
    files: list[str]


def open_bundle(data: bytes) -> Bundle:
    """The bundle in `data`, checked as a bundle any upload could have stored. Refused as "missing"
    when it is not a valid one."""
    try:
        if len(data) > MAX_BUNDLE_BYTES + 1024 * 1024:
            raise ValueError()
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = archive.infolist()
        if (len(infos) > MAX_BUNDLE_FILES + 1
                or sum(i.file_size for i in infos if i.filename != MANIFEST) > MAX_BUNDLE_BYTES):
            raise ValueError()
        names = [i.filename for i in infos]
        if len(set(names)) != len(names) or MANIFEST not in names:
            raise ValueError()
        if any(n != MANIFEST and not valid_project_path(n) for n in names):
            raise ValueError()
        if archive.getinfo(MANIFEST).file_size > 65536:
            raise ValueError()
        manifest = json.loads(archive.read(MANIFEST))
        entry = manifest["entrypoint"]
        if not valid_project_path(entry) or not entry.lower().endswith((".html", ".htm")) or entry not in names:
            raise ValueError()
        return Bundle(archive, entry, sorted(n for n in names if n != MANIFEST))
    except (ValueError, KeyError, TypeError, zipfile.BadZipFile, RuntimeError, OSError):
        raise FileRejected("missing", BUNDLE_UNAVAILABLE)


@dataclass(frozen=True)
class UrlParts:
    """A URL's scheme, its host name as the URL parser gives it ("" when it names none; an IPv6
    zone keeps its case), and whether it carries a user name or a password."""

    scheme: str
    host: str
    has_credentials: bool


class UrlSplitter(Protocol):
    # [DRIVEN-PORT]: UrlSplitter.__call__(url)
    def __call__(self, url: str) -> UrlParts:
        """Concept: a live preview's URL, read into its parts.
        Contract: returns the parts of `url`: its scheme, its host name as the URL parser gives it (empty
        when it names none) and whether it carries a user name or a password. It raises ValueError when
        `url` is not a valid URL (a bad port or a bad bracketed host).
        """


def live_preview_url(url: str, split: UrlSplitter) -> str:
    """The URL a live preview may show: https anywhere, or http on this machine (browsers allow both
    in a frame). Refused as "invalid" otherwise."""
    url = (url or "").strip()
    if not url or len(url) > MAX_PREVIEW_URL or any(ord(c) < 33 for c in url):
        raise FileRejected("invalid", "Enter the full preview address, for example https://name.trycloudflare.com.")
    try:
        parts = split(url)
    except ValueError:
        raise FileRejected("invalid", "The preview address is not a valid URL.")
    host = parts.host.lower()
    if not host:
        raise FileRejected("invalid", "The preview address has no host.")
    if parts.has_credentials:
        raise FileRejected("invalid", "Remove the user name or password from the preview address.")
    if parts.scheme == "https" or (parts.scheme == "http" and host in LOOPBACK):
        return url
    if parts.scheme == "http":
        raise FileRejected("invalid", "Use an https address. Browsers block plain http pages inside the workspace; "
                                      "a tunnel such as cloudflared gives your local server an https address.")
    raise FileRejected("invalid", "Only https addresses can be previewed.")


def default_preview_title(url: str, split: UrlSplitter) -> str:
    return split(url).host or "Live preview"


@dataclass(frozen=True)
class LivePreview:
    url: str
    title: str


def live_preview_of(data: bytes, split: UrlSplitter) -> LivePreview:
    """The URL and title a live preview's stored content holds. Refused as "missing" when the
    content is not a live preview's, including JSON nested past the decoder's limit
    (RecursionError, a RuntimeError)."""
    try:
        stored = json.loads(data)
        return LivePreview(live_preview_url(stored["url"], split), str(stored.get("title") or "")[:120])
    except (FileRejected, ValueError, KeyError, TypeError, RuntimeError, OSError):
        raise FileRejected("missing", _MISSING[LIVE_PREVIEW_TYPE])


# ---------------------------------------------------------------------------
# Requests and results
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProjectRequest:
    title: str
    room: str | None
    visibility: str
    expected_revision: str | None
    entrypoint: str
    files: tuple[BundleFile, ...]


@dataclass(frozen=True)
class PreviewRequest:
    url: str
    title: str | None
    room: str | None
    visibility: str


@dataclass
class Published:
    """A committed publication. `record` is the record as the store holds it after the old content
    was dropped, `change` its upload event, built from that record."""

    record: StoredFile
    change: FileChange


@dataclass
class PublishedPreview(Published):
    title: str
    url: str


@dataclass(frozen=True)
class ProjectInfo:
    id: str
    revision: str


@dataclass(frozen=True)
class ProjectPreview:
    """An opened web project preview: its ticket's token names the bundle the preview shows."""

    id: str
    revision: str
    entrypoint: str
    files: list[str]
    can_update: bool
    ticket: str
    expires_in: int


@dataclass(frozen=True)
class LivePreviewView:
    id: str
    url: str
    title: str
    can_update: bool


# ---------------------------------------------------------------------------
# Driven ports
# ---------------------------------------------------------------------------

class PublicationRooms(Protocol):
    # [DRIVEN-PORT]: PublicationRooms.chat_has_message(first, second)
    def chat_has_message(self, first: str, second: str) -> bool:
        """Concept: the one-to-one chat a new web project or live preview names.
        Contract: answers whether the one-to-one chat between the addresses `first` and `second` holds a
        posted message. Files decides from it, and from Rooms and Access for a named room, whether the
        caller may publish there.
        Not guaranteed: that the chat keeps the message after the read.
        """


@dataclass(frozen=True)
class TicketGrant:
    """A preview ticket: the record and the stored bundle it was issued for, whether it has
    expired, and the identity of the reader it was issued to."""

    file_id: str
    storage_key: str
    expired: bool
    kind: str
    email: str | None
    agent_name: str | None


class PreviewTickets(Protocol):
    # [DRIVEN-PORT]: PreviewTickets.issue(reader, record, seconds)
    def issue(self, reader: HeldReader, record: StoredFile, seconds: int) -> str:
        """Concept: a web project preview's tickets, and the Workspace facts that rebuild a ticket's reader.
        Contract: stages a ticket for `record`'s current bundle and the reader's identity, valid for
        `seconds`, after dropping every expired ticket; returns the ticket's token, which the store keeps
        only as a hash.
        """

    # [DRIVEN-PORT]: PreviewTickets.grant(token)
    def grant(self, token: str) -> TicketGrant | None:
        """Concept: a web project preview's tickets, and the Workspace facts that rebuild a ticket's reader.
        Contract: returns the ticket the token names, in any Workspace, with whether it has expired; None
        when there is none.
        """

    # [DRIVEN-PORT]: PreviewTickets.workspace_open(workspace_id)
    def workspace_open(self, workspace_id: str) -> bool:
        """Concept: a web project preview's tickets, and the Workspace facts that rebuild a ticket's reader.
        Contract: answers whether the Workspace exists and is not deleted.
        """

    # [DRIVEN-PORT]: PreviewTickets.role(workspace_id, email)
    def role(self, workspace_id: str, email: str | None) -> str | None:
        """Concept: a web project preview's tickets, and the Workspace facts that rebuild a ticket's reader.
        Contract: returns the person's role in the Workspace, None when they have none.
        Not guaranteed: that the role stays as read.
        """

    # [DRIVEN-PORT]: PreviewTickets.agent_owner(workspace_id, agent_name)
    def agent_owner(self, workspace_id: str, agent_name: str | None) -> tuple[bool, str | None]:
        """Concept: a web project preview's tickets, and the Workspace facts that rebuild a ticket's reader.
        Contract: answers whether the agent is a member of the Workspace, and its owner's email.
        Not guaranteed: that the membership stays as read.
        """

    # [DRIVEN-PORT]: PreviewTickets.readable(workspace_id, reader, record)
    def readable(self, workspace_id: str, reader: FileReader, record: StoredFile) -> bool:
        """Concept: a web project preview's tickets, and the Workspace facts that rebuild a ticket's reader.
        Contract: answers the legacy Access read right of the reader on `record`, in the Workspace
        `workspace_id`.
        Not guaranteed: that the read right stays as read.
        """


class PublicationRecords(FileRecords, Protocol):
    # [DRIVEN-PORT]: PublicationRecords.lock(file_id)
    def lock(self, file_id: str) -> StoredFile | None:
        """Concept: the file records the publications change.
        Contract: returns the record `file_id` names, in any Workspace and any state, locked for the
        operation's unit of work: another operation that locks it waits until this one commits or rolls
        back. None when there is no such record.
        """


class PublicationContent(FileContent, Protocol):
    def store_now(self, workspace_id: str, file_id: str, name: str, data: bytes) -> str:
        """Store content under a new name, on the calling thread; returns its storage key. A publication
        runs on a worker thread and waits there. `FileContent.store_now` declares it.
        """

    # [DRIVEN-PORT]: PublicationContent.drop_now(storage_key)
    def drop_now(self, storage_key: str) -> None:
        """Concept: the content of a publication.
        Contract: drops stored content, on the calling thread: a publication runs on a worker thread and
        waits there for its `store_now` and its drops.
        """


# ---------------------------------------------------------------------------
# Driving port
# ---------------------------------------------------------------------------

class FilePublicationsPort(Protocol):
    """Web projects and live previews. Each operation a caller makes holds the caller's reader once and
    asks every access fact with it; project_asset instead rebuilds the reader its ticket names, as the
    Workspace knows it at the read (a person's role then, an agent's owner then).
    Reads: project_info, open_project_preview, open_live_preview and live_preview find the record by id,
    unlocked, in any Workspace and state, and refuse as "missing" ("Project not available." or "Live
    preview not available.") a record that does not exist, is in another Workspace, is not active, lacks
    the publication's media type or that the reader may not read, the read right asked last. Stored content
    that cannot be read or is not a live preview's, JSON nested deeper than the decoder allows included,
    is refused as "missing". open_project_preview reads the bundle (an outside wait) before it drops every
    expired ticket and adds an hour's ticket for the current bundle and the reader, then answers the act
    right.
    A bundle is built from the request's files after the title is checked, refusing as "invalid", in
    order: an entry page that is not an HTML path a bundle may hold; a path a bundle may not hold, or one
    given twice; content that is not base64; more than 25 MB of files; an entry page the files do not
    include. A path a bundle may hold is relative, at most 512 characters, has no hidden or dependency
    folder, holds none of `\\ : % ? #` or a control character, and is not the manifest's name. A live
    preview shows an https URL on any host, or an http URL on localhost, 127.0.0.1 or ::1.
    The room of a new publication: a name starting "dm:" is a one-to-one chat, open to the caller when
    the caller's label is one side, the other side is a named person or agent, and the chat holds a posted
    message, stored under its two sides in sorted order; any other name is a room, open when no room has
    that name, or when it is not deleted and the caller may read it; an empty name is kept unchecked.
    What a publication writes: a new record is owned as a Files upload's is, its uploader the caller's
    label, private or public as asked or inheriting; an update keeps the room, visibility, owner and
    uploader. The record's name is the title with ".webproject.zip" or ".livepreview.json"; a live
    preview's title is the request's, else on an update the stored one, else the URL's host. Content is
    stored under a new name ("project.zip" or "live-preview.json").
    Commit points: a publication runs on a worker thread; it opens its unit of work before holding the
    reader. An update locks its record before reading the stored title and before the storage save, until
    its commit, so a competing update waits and then reads the committed record (a stale web project
    revision is refused; a live preview proceeds). A new publication takes no lock, so two with one title
    are both saved under the same name. The storage save precedes any record write; one commit writes the
    record. The upload event is built after the old content is dropped, from the record as then stored.
    Boundary then records the event (a file upload event to the record's room or the Workspace, presenting
    the request's token, else the shared credential as held after the commit); a refused record leaves
    the publication saved. A live preview an agent published then closes the agents' tabs on its site,
    whether or not the event was recorded.
    """

    # [DRIVING-PORT]: FilePublicationsPort.project_info(reader, project_id)
    def project_info(self, reader: FileReader, project_id: str) -> ProjectInfo:
        """Use case: G2.3.
        Concept: a web project's identity and revision.
        Contract: returns the id and revision of the web project. It refuses as "missing" a record that is
        not an active web project of the scope's Workspace or that the reader may not read. It opens no
        unit of work.
        """

    # [DRIVING-PORT]: FilePublicationsPort.open_project_preview(reader, project_id)
    def open_project_preview(self, reader: FileReader, project_id: str) -> ProjectPreview:
        """Use case: G2.4.
        Concept: opening a web project's preview.
        Contract: commits a ticket for the project's current bundle, then answers the project's revision,
        entrypoint and files, the ticket's token and its lifetime, and whether the reader may update the
        project. It refuses, in order: a project the reader may not read ("missing"); a bundle that does
        not read or is not valid ("missing").
        """

    # [DRIVING-PORT]: FilePublicationsPort.project_asset(ticket, path)
    def project_asset(self, ticket: str, path: str) -> bytes:
        """Use case: G2.5.
        Concept: one file of a web project's bundle, read with a preview ticket.
        Contract: returns the content of the file `path` in the bundle a preview ticket names, in any
        Workspace. It refuses as "missing" with the preview's message, in order: no ticket, or an expired
        one; a record that is not active or no longer holds the ticket's bundle; a deleted Workspace; a
        person without a role or an agent that is not a member; a reader without the read right; a path a
        bundle may not hold. Then a bundle that does not read or is not valid is refused as "missing" with
        the bundle's message, and a path the bundle does not hold with the preview's. It opens no unit of
        work.
        """

    # [DRIVING-PORT]: FilePublicationsPort.open_live_preview(reader, preview_id)
    def open_live_preview(self, reader: FileReader, preview_id: str) -> LivePreviewView:
        """Use case: G2.6.
        Concept: a live preview's URL and title.
        Contract: returns the live preview's id, URL and title, and whether the reader may update it. It
        refuses as "missing" a record that is not an active live preview of the scope's Workspace, that
        the reader may not read, or whose content is not a live preview's. It opens no unit of work.
        """

    # [DRIVING-PORT]: FilePublicationsPort.live_preview(reader, preview_id)
    def live_preview(self, reader: FileReader, preview_id: str) -> LivePreview:
        """Use case: G2.7.
        Concept: a live preview's URL and title.
        Contract: returns the live preview's URL and title, with the refusals of `open_live_preview`. It
        opens no unit of work.
        """

    # [DRIVING-PORT]: FilePublicationsPort.stored_live_preview(data)
    def stored_live_preview(self, data: bytes) -> LivePreview:
        """Use case: G1.1.
        Concept: a live preview's URL and title.
        Contract: returns the URL and title in a live preview's stored content; refused as "missing" when
        the content is not a live preview's. It reads no store.
        """

    # [DRIVING-PORT]: FilePublicationsPort.publish_web_project(writer, project_id, request)
    def publish_web_project(self, writer: FileWriter, project_id: str | None, request: ProjectRequest) -> Published:
        """Use case: G2.1.
        Concept: publishing or updating a web project.
        Contract: in one unit of work, locks an updated project's record, stores the bundle, adds or
        updates the record and commits. A failed commit rolls back and drops the new content. After the
        commit the old content is dropped; a failed drop is ignored. It returns the record with its upload
        event, which the caller records. It refuses, in order: an update of a project the caller may not
        read ("missing"), may not act on ("forbidden"), or whose revision is not `expected_revision`
        ("conflict"); a new project in a room the caller may not publish into ("missing"); a new project
        that inherits with no room, a blank title, then a bad bundle ("invalid"). An update keeps its room
        and visibility.
        Not guaranteed: one change across the record and the content store.
        """

    # [DRIVING-PORT]: FilePublicationsPort.publish_live_preview(writer, preview_id, request)
    def publish_live_preview(self, writer: FileWriter, preview_id: str | None,
                             request: PreviewRequest) -> PublishedPreview:
        """Use case: G2.2.
        Concept: publishing or updating a live preview.
        Contract: in one unit of work, locks an updated preview's record, stores the URL and title, adds or
        updates the record and commits, as `publish_web_project` does. It returns the record with its
        upload event, its title and its URL. It refuses, in order: a URL a preview may not show
        ("invalid"); an update of a preview the caller may not read ("missing") or may not act on
        ("forbidden"); a new preview in a room the caller may not publish into ("missing"), or that
        inherits with no room ("invalid"). An update with no title keeps the stored preview's title, read
        from its content under the lock; an update keeps its room and visibility.
        """


class FilePublications:
    def __init__(self, work: UnitOfWork, files: PublicationRecords, content: PublicationContent,
                 access: FileAccess, chats: PublicationRooms, tickets: PreviewTickets, split: UrlSplitter,
                 rooms: Rooms, room_access: Access):
        self.work = work
        self.files = files
        self.content = content
        self.access = access
        self.chats = chats
        self.tickets = tickets
        self.split = split
        self.rooms = rooms
        self.room_access = room_access

    # -- reads --------------------------------------------------------------------

    def _readable(self, held: HeldReader, record: StoredFile | None, content_type: str) -> StoredFile:
        """The record, when it is an active publication of `content_type` in the scope's Workspace
        that the reader may read; refused as "missing" otherwise, the read right asked last."""
        if (record is None or str(record.workspace_id) != self.files.workspace_id() or record.status != "active"
                or record.content_type != content_type or not self.access.readable(held, record)):
            raise FileRejected("missing", _MISSING[content_type])
        return record

    def _found(self, reader: FileReader, file_id: str, content_type: str) -> tuple[HeldReader, StoredFile]:
        held = self.access.hold(reader)
        return held, self._readable(held, self.files.by_id(file_id), content_type)

    def project_info(self, reader, project_id):
        _, record = self._found(reader, project_id, PROJECT_TYPE)
        return ProjectInfo(record.id, project_revision(record))

    def _bundle(self, record: StoredFile) -> Bundle:
        try:
            data = self.content.load(record)
        except (ValueError, KeyError, TypeError, RuntimeError, OSError):
            raise FileRejected("missing", BUNDLE_UNAVAILABLE)
        return open_bundle(data)

    def open_project_preview(self, reader, project_id):
        """Refuses, in order: a project the reader may not read ("missing"); a bundle that does not
        read or is not valid ("missing"). Commits a ticket for the bundle, then answers whether the
        reader may update the project."""
        self.work.open()
        held, record = self._found(reader, project_id, PROJECT_TYPE)
        bundle = self._bundle(record)
        bundle.archive.close()
        token = self.tickets.issue(held, record, PREVIEW_TICKET_SECONDS)
        self.work.write()
        self.work.commit()
        return ProjectPreview(record.id, project_revision(record), bundle.entrypoint, bundle.files,
                              self.access.right(held, record, "act").allowed, token, PREVIEW_TICKET_SECONDS)

    def project_asset(self, ticket, path):
        """The content of the file `path` in the bundle a preview ticket names. Refused as "missing"
        with the preview's message, in order: no ticket, or an expired one; a record that is not
        active or no longer holds the ticket's bundle; a deleted Workspace; a person without a role
        or an agent that is not a member; a reader without the read right; a path a bundle may not
        hold. Then a bundle that does not read or is not valid is refused as "missing" with the
        bundle's message, and a path the bundle does not hold with the preview's."""
        denied = FileRejected("missing", PREVIEW_UNAVAILABLE)
        grant = self.tickets.grant(ticket)
        if grant is None or grant.expired:
            raise denied
        record = self.files.by_id(grant.file_id)
        if record is None or record.status != "active" or record.storage_key != grant.storage_key:
            raise denied
        workspace = record.workspace_id
        if not self.tickets.workspace_open(workspace):
            raise denied
        reader = self._ticket_reader(workspace, grant)
        if reader is None or not self.tickets.readable(workspace, reader, record):
            raise denied
        if not valid_project_path(path):
            raise denied
        bundle = self._bundle(record)
        with bundle.archive:
            try:
                return bundle.archive.read(path)
            except KeyError:
                raise denied

    def _ticket_reader(self, workspace: str, grant: TicketGrant) -> FileReader | None:
        """The ticket's reader as the Workspace knows it now: a person keeps a role, an agent stays a
        member and takes its owner as it is now."""
        if grant.kind == "human":
            role = self.tickets.role(workspace, grant.email)
            return reader_of("human", email=grant.email, role=role) if role else None
        if grant.kind == "agent":
            member, owner = self.tickets.agent_owner(workspace, grant.agent_name)
            return reader_of("agent", agent_name=grant.agent_name, owner_email=owner) if member else None
        try:
            return reader_of(grant.kind, email=grant.email, agent_name=grant.agent_name)
        except ValueError:
            return None

    def open_live_preview(self, reader, preview_id):
        held, record = self._found(reader, preview_id, LIVE_PREVIEW_TYPE)
        preview = self._stored_preview(record)
        return LivePreviewView(record.id, preview.url, preview.title, self.access.right(held, record, "act").allowed)

    def live_preview(self, reader, preview_id):
        _, record = self._found(reader, preview_id, LIVE_PREVIEW_TYPE)
        return self._stored_preview(record)

    def _stored_preview(self, record: StoredFile) -> LivePreview:
        try:
            data = self.content.load(record)
        except (ValueError, KeyError, TypeError, RuntimeError, OSError):
            raise FileRejected("missing", _MISSING[LIVE_PREVIEW_TYPE])
        return self.stored_live_preview(data)

    def stored_live_preview(self, data):
        """The URL and title in a live preview's stored content; refused as "missing" when the
        content is not a live preview's. Reads no store."""
        return live_preview_of(data, self.split)

    # -- writes -------------------------------------------------------------------

    def _for_update(self, held: HeldReader, file_id: str, content_type: str, refused: str) -> StoredFile:
        record = self._readable(held, self.files.lock(file_id), content_type)
        if not self.access.right(held, record, "act").allowed:
            raise FileRejected("forbidden", refused)
        return record

    def _room(self, writer: FileWriter, held: HeldReader, name: str) -> str:
        """The room a new publication goes into, as the store names it. A name that starts "dm:"
        names a one-to-one chat: the caller must be one of its two sides, the other side a person or
        an agent, and the chat must hold a message; the chat is named by its two sides in sorted
        order. Any other name is kept when no room record has it, or when the room is not deleted
        and the caller may see it. Refused as "missing" otherwise."""
        refused = FileRejected("missing", "Thread not available.")
        if name.startswith("dm:"):
            actor = label_of(writer.reader)
            addresses = name[3:].split(",")
            if len(addresses) == 1:
                addresses.append(actor)
            if len(addresses) != 2 or actor not in addresses or len(set(addresses)) != 2:
                raise refused
            counterpart = next(address for address in addresses if address != actor)
            if not counterpart.startswith(("human:", "openagents:")) or not counterpart.split(":", 1)[1]:
                raise refused
            if not self.chats.chat_has_message(actor, counterpart):
                raise refused
            return "dm:" + ",".join(sorted(addresses))
        room = self.rooms.room(name)
        # A deleted room is refused before Access is asked, as before.
        if room is not None and (room.status == "deleted" or not self.room_access.can_view_room(held, room)):
            raise refused
        return name

    def publish_web_project(self, writer, project_id, request):
        """Refuses, in order: an update of a project the caller may not read ("missing"), may not act
        on ("forbidden"), or whose revision is not `expected_revision` ("conflict"); a new project in a
        room the caller may not publish into ("missing"); a new project that inherits with no room, a
        blank title, then a bad bundle ("invalid"). An update keeps its room and visibility."""
        self.work.open()
        held = self.access.hold(writer.reader)
        record = None
        room = request.room
        if project_id:
            record = self._for_update(held, project_id, PROJECT_TYPE, "You cannot update this project.")
            if request.expected_revision != project_revision(record):
                raise FileRejected("conflict", "The project changed. Refresh it before uploading an update.")
        elif room:
            room = self._room(writer, held, room)
        if record is None and request.visibility == "inherit" and not room:
            raise FileRejected("invalid", "Select a thread to inherit its sharing.")
        title = request.title.strip()
        if not title:
            raise FileRejected("invalid", "Enter a project name.")
        data = build_bundle(request.entrypoint, request.files)
        return self._publish(writer, record, room, request.visibility, title + PROJECT_SUFFIX, PROJECT_TYPE,
                             "project.zip", data)

    def publish_live_preview(self, writer, preview_id, request):
        """Refuses, in order: a URL a preview may not show ("invalid"); an update of a preview the
        caller may not read ("missing") or may not act on ("forbidden"); a new preview in a room the
        caller may not publish into ("missing"), or that inherits with no room ("invalid"). An update
        with no title keeps the stored preview's title, read from its content under the lock; an
        update keeps its room and visibility."""
        url = live_preview_url(request.url, self.split)
        self.work.open()
        held = self.access.hold(writer.reader)
        given = (request.title or "").strip()
        room = request.room
        if preview_id:
            record = self._for_update(held, preview_id, LIVE_PREVIEW_TYPE, "You cannot update this live preview.")
            title = given or self._stored_preview(record).title or default_preview_title(url, self.split)
        else:
            record = None
            if room:
                room = self._room(writer, held, room)
            if request.visibility == "inherit" and not room:
                raise FileRejected("invalid", "Select a thread to inherit its sharing.")
            title = given or default_preview_title(url, self.split)
        data = json.dumps({"url": url, "title": title}).encode()
        published = self._publish(writer, record, room, request.visibility, title + LIVE_PREVIEW_SUFFIX,
                                  LIVE_PREVIEW_TYPE, "live-preview.json", data)
        return PublishedPreview(published.record, published.change, title, url)

    def _publish(self, writer: FileWriter, record: StoredFile | None, room: str | None, visibility: str,
                 filename: str, content_type: str, name: str, data: bytes) -> Published:
        """Store the content, add or update the record, and commit. A failed commit rolls back and
        drops the new content. After the commit the old content is dropped; a failed drop is ignored.
        The event is built from the record as the store holds it after that drop."""
        label = label_of(writer.reader)
        storage_key = self.content.store_now(self.files.workspace_id(), str(uuid.uuid4()), name, data)
        old_key = record.storage_key if record is not None else None
        if record is None:
            record = self.files.add(NewFile(
                str(uuid.uuid4()), filename, content_type, len(data), storage_key, label,
                owner_for(writer.reader, writer.source), None if visibility == "inherit" else visibility, room,
            ), flush=False)
        else:
            record.filename = filename
            record.content_type = content_type
            record.size = len(data)
            record.storage_key = storage_key
            self.files.save(record)
        try:
            self.work.write()
            self.work.commit()
        except Exception:
            self.work.rollback()
            self.content.drop_now(storage_key)
            raise
        if old_key:
            try:
                self.content.drop_now(old_key)
            except Exception:
                pass
        change = FileChange(
            type=FileChangeKind.UPLOADED, source=label,
            target=f"channel/{record.channel_name}" if record.channel_name else "core",
            payload={"file_id": record.id, "filename": record.filename, "content_type": content_type,
                     "size": record.size})
        return Published(record, change)
