"""Files publications: a web project and a live preview, each one file record that holds its content.

A web project's content is its bundle; a live preview's content is the URL it shows and its
title. The publication decisions are made here: which record an update acts on and who may update
it, the refusal order, the room a new publication goes into, its owner and who sees it, the name
it is stored under, and each commit point. FileRecords finds, locks and stages the record,
FileContent stores, reads and drops the content, FileAccess answers the read and act rights,
PublicationRooms says whether the caller may publish into a room, and UrlSplitter splits a live
preview's URL into its parts.

A publication runs on a worker thread, off the event loop: its storage save and its drops are
waits on that thread (FileContent.store_now, FileContent.drop_now). Boundary records the upload
event after the operation returns.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from app.business.conversations import UnitOfWork
from app.business.file_writes import FileRecords, FileWriter, NewFile, label_of, owner_for
from app.business.files import FileAccess, FileContent, FileReader, FileRejected, HeldReader, StoredFile
from app.business.owned_changes import FileChange, FileChangeKind

PROJECT_TYPE = "application/vnd.openagents.web-project+zip"
PROJECT_SUFFIX = ".webproject.zip"
LIVE_PREVIEW_TYPE = "application/vnd.openagents.live-preview+json"
LIVE_PREVIEW_SUFFIX = ".livepreview.json"
MAX_PREVIEW_URL = 2048
LOOPBACK = {"localhost", "127.0.0.1", "::1", "[::1]"}
_MISSING = {PROJECT_TYPE: "Project not available.", LIVE_PREVIEW_TYPE: "Live preview not available."}


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def project_revision(record: StoredFile) -> str:
    """A web project's revision: it names the stored bundle, so each update gives a new one."""
    return hashlib.sha256(record.storage_key.encode()).hexdigest()[:24]


@dataclass(frozen=True)
class UrlParts:
    """A URL's scheme, its host in lower case ("" when it names none), and whether it carries a user
    name or a password."""

    scheme: str
    host: str
    has_credentials: bool


class UrlSplitter(Protocol):
    def __call__(self, url: str) -> UrlParts:
        """The parts of `url`. Raises ValueError when `url` is not a valid URL (a bad port or a bad
        bracketed host)."""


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
    if not parts.host:
        raise FileRejected("invalid", "The preview address has no host.")
    if parts.has_credentials:
        raise FileRejected("invalid", "Remove the user name or password from the preview address.")
    if parts.scheme == "https" or (parts.scheme == "http" and parts.host in LOOPBACK):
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
    content is not a live preview's."""
    try:
        stored = json.loads(data)
        return LivePreview(live_preview_url(stored["url"], split), str(stored.get("title") or "")[:120])
    except (FileRejected, ValueError, KeyError, TypeError):
        raise FileRejected("missing", _MISSING[LIVE_PREVIEW_TYPE])


# ---------------------------------------------------------------------------
# Requests and results
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProjectRequest:
    """A web project publish. `bundle` builds the project's bundle when the operation asks for it,
    and refuses a bad project as "invalid"."""

    title: str
    room: str | None
    visibility: str
    expected_revision: str | None
    bundle: Callable[[], bytes]


@dataclass(frozen=True)
class PreviewRequest:
    url: str
    title: str | None
    room: str | None
    visibility: str


@dataclass(frozen=True)
class Publication:
    """A publication's record, found for the held reader that may read it."""

    record: StoredFile
    reader: HeldReader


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


# ---------------------------------------------------------------------------
# Driven ports
# ---------------------------------------------------------------------------

class PublicationRooms(Protocol):
    def room(self, reader: HeldReader, name: str) -> str | None:
        """The room `name` as the store names it, when the reader may publish into it, else None.

        A name that starts "dm:" names a one-to-one chat; the reader may publish into it when it is one
        of the chat's two sides and the chat has a message. Any other name names a room; the reader
        may publish into it when no room has that name, or the room is not deleted and the reader
        sees it."""


class PublicationRecords(FileRecords, Protocol):
    def lock(self, file_id: str) -> StoredFile | None:
        """The record `file_id` names, in any Workspace and any state, locked for the operation's
        unit of work: another operation that locks it waits until this one commits or rolls back."""


class PublicationContent(FileContent, Protocol):
    def store_now(self, workspace_id: str, file_id: str, name: str, data: bytes) -> str: ...

    def drop_now(self, storage_key: str) -> None:
        """Drop stored content, on the calling thread."""


# ---------------------------------------------------------------------------
# Driving port
# ---------------------------------------------------------------------------

class FilePublicationsPort(Protocol):
    def publication(self, reader: FileReader, file_id: str, content_type: str) -> Publication: ...

    def may_update(self, publication: Publication) -> bool: ...

    def live_preview(self, publication: Publication) -> LivePreview: ...

    def stored_live_preview(self, data: bytes) -> LivePreview: ...

    def publish_web_project(self, writer: FileWriter, project_id: str | None, request: ProjectRequest) -> Published: ...

    def publish_live_preview(self, writer: FileWriter, preview_id: str | None,
                             request: PreviewRequest) -> PublishedPreview: ...


class FilePublications:
    def __init__(self, work: UnitOfWork, files: PublicationRecords, content: PublicationContent,
                 access: FileAccess, rooms: PublicationRooms, split: UrlSplitter):
        self.work = work
        self.files = files
        self.content = content
        self.access = access
        self.rooms = rooms
        self.split = split

    # -- reads --------------------------------------------------------------------

    def _readable(self, held: HeldReader, record: StoredFile | None, content_type: str) -> StoredFile:
        """The record, when it is an active publication of `content_type` in the scope's Workspace
        that the reader may read; refused as "missing" otherwise, the read right asked last."""
        if (record is None or str(record.workspace_id) != self.files.workspace_id() or record.status != "active"
                or record.content_type != content_type or not self.access.readable(held, record)):
            raise FileRejected("missing", _MISSING[content_type])
        return record

    def publication(self, reader, file_id, content_type):
        held = self.access.hold(reader)
        return Publication(self._readable(held, self.files.by_id(file_id), content_type), held)

    def may_update(self, publication):
        return self.access.right(publication.reader, publication.record, "act").allowed

    def live_preview(self, publication):
        return self._stored_preview(publication.record)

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

    def _room(self, held: HeldReader, room: str) -> str:
        found = self.rooms.room(held, room)
        if found is None:
            raise FileRejected("missing", "Thread not available.")
        return found

    def publish_web_project(self, writer, project_id, request):
        """Refuses, in order: an update of a project the caller may not read ("missing"), may not act
        on ("forbidden"), or whose revision is not `expected_revision` ("conflict"); a new project in a
        room the caller may not publish into ("missing"); a new project that inherits with no room, a
        blank title, then a bad bundle ("invalid"). An update keeps its room and visibility."""
        held = self.access.hold(writer.reader)
        record = None
        room = request.room
        if project_id:
            record = self._for_update(held, project_id, PROJECT_TYPE, "You cannot update this project.")
            if request.expected_revision != project_revision(record):
                raise FileRejected("conflict", "The project changed. Refresh it before uploading an update.")
        elif room:
            room = self._room(held, room)
        if record is None and request.visibility == "inherit" and not room:
            raise FileRejected("invalid", "Select a thread to inherit its sharing.")
        title = request.title.strip()
        if not title:
            raise FileRejected("invalid", "Enter a project name.")
        data = request.bundle()
        return self._publish(writer, record, room, request.visibility, title + PROJECT_SUFFIX, PROJECT_TYPE,
                             "project.zip", data)

    def publish_live_preview(self, writer, preview_id, request):
        """Refuses, in order: a URL a preview may not show ("invalid"); an update of a preview the
        caller may not read ("missing") or may not act on ("forbidden"); a new preview in a room the
        caller may not publish into ("missing"), or that inherits with no room ("invalid"). An update
        with no title keeps the stored preview's title, read from its content; an update keeps its
        room and visibility."""
        url = live_preview_url(request.url, self.split)
        held = self.access.hold(writer.reader)
        given = (request.title or "").strip()
        room = request.room
        if preview_id:
            record = self._for_update(held, preview_id, LIVE_PREVIEW_TYPE, "You cannot update this live preview.")
            title = given or self._stored_preview(record).title or default_preview_title(url, self.split)
        else:
            record = None
            if room:
                room = self._room(held, room)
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
