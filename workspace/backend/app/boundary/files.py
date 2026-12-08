"""Bind the Files reads and writes to a request's existing database session."""

from contextlib import contextmanager

from app.boundary.owned_change_recording import record_file_change
from app.business.file_publications import FilePublicationsPort
from app.business.file_writes import FileWritesPort
from app.business.files import FileReader, FileRejected, FilesPort, reader_of

_operations: FilesPort
_writes: FileWritesPort
_publications: FilePublicationsPort
_STATUS = {"missing": 404, "forbidden": 403, "invalid": 400, "conflict": 409, "gone": 410,
           "unavailable": 503}


def bind_files(operations: FilesPort, writes: FileWritesPort, open_scope, room_folder):
    global _operations, _writes, _open_scope, _room_folder
    _operations, _writes, _open_scope, _room_folder = operations, writes, open_scope, room_folder


@contextmanager
def file_reads(db, workspace_id):
    with _open_scope(db, workspace_id):
        yield _operations


@contextmanager
def file_writes(db, workspace_id):
    """The write operations, in a scope on the request's session: they commit it."""
    with _open_scope(db, workspace_id):
        yield _writes


def bind_file_publications(publications: FilePublicationsPort):
    global _publications
    _publications = publications


@contextmanager
def file_publications(db, workspace_id):
    """The web project and live preview operations, in a scope on the request's session: a
    publish commits it."""
    with _open_scope(db, workspace_id):
        yield _publications


@contextmanager
def project_assets(db):
    """The web project asset read, in a scope on the request's session. The request names no
    Workspace: the asset's ticket names its record, and the record its Workspace."""
    with _open_scope(db, None):
        yield _publications


def stored_live_preview(data: bytes):
    """The URL and title a live preview's stored content holds (Files' rule, no store read)."""
    return _publications.stored_live_preview(data)


def file_reader(viewer) -> FileReader:
    """The Files reader for a resolved caller (services/visibility.resolve_viewer)."""
    return reader_of(viewer.kind, email=viewer.email, role=viewer.role, agent_name=viewer.agent_name,
                     owner_email=viewer.owner_email)


def rejection_status(exc: FileRejected) -> int:
    return _STATUS[exc.reason]


def located_file(db, file_id: str, *, trashed: bool = False, movable: bool = False):
    """The record a file id names, found before the caller is known, or FileRejected.

    No Workspace is known yet, so the scope names none; the request keeps the
    record, and read_file or the write decides on it once the caller is known.
    """
    with file_reads(db, None) as files:
        return files.locate(file_id, trashed=trashed, movable=movable)


def file_details(db, workspace_id, reader, file) -> dict:
    """The access metadata a write's answer carries, for the reader the write held."""
    with file_reads(db, workspace_id) as files:
        return files.details(reader, file)


def poster_image(db, workspace_id, opened, viewer, credential):
    """A video file's poster, made after the request's session is closed: the job can take long."""
    with file_reads(db, workspace_id) as files:
        requester = files.poster_owner(file_reader(viewer), credential)
    job = opened.poster(requester)
    db.close()
    return job()


# ---------------------------------------------------------------------------
# Event recording
# ---------------------------------------------------------------------------

class EventRecorder:
    """Records the events of changes a request already committed.

    `token` is the Workspace token the request presented, or None. Without one, each event presents
    the shared Workspace credential as the Workspace holds it when that event is recorded: a
    credential rotated after an earlier event's commit is read again.
    """

    def __init__(self, db, workspace, token):
        self.db, self.workspace, self.token = db, workspace, token

    def record(self, changes) -> None:
        """Record each committed change's event, in order, each in its own commit."""
        for change in changes:
            record_file_change(self.db, self.workspace, change, token=self.token or self.workspace.password_hash)


def room_folder_follows(db, workspace_id, room: str) -> None:
    """The Room to Files bridge for the channel PATCH: the renamed room's folder takes its title,
    in the caller's transaction. The bridge swallows an exception the follow raises, but a failed
    write leaves the transaction unusable, so the rename then fails with it."""
    _room_folder(db, workspace_id, room)


# ---------------------------------------------------------------------------
# Bots
# ---------------------------------------------------------------------------

def bot_read(db, workspace_id, agent_name, owner_email, file_id, path):
    """The file the bot may read opened for it, or None."""
    with file_reads(db, workspace_id) as files:
        return files.bot_read(files.bot_reader(agent_name, owner_email), file_id, path)


class BotListing:
    """What workspace_list_files lists, read when the tool asks for it.

    The bot's reader, its sharing included, is settled when the listing is
    made, before the tool resolves the folder it lists.
    """

    def __init__(self, db, workspace_id, agent_name, owner_email):
        self._args = db, workspace_id
        with file_reads(db, workspace_id) as files:
            self._bot = files.bot_reader(agent_name, owner_email)

    def folder(self, folder: str) -> str:
        with file_reads(*self._args) as files:
            return files.bot_folder(folder)

    def files(self, folder: str) -> list:
        with file_reads(*self._args) as files:
            return files.bot_files(self._bot, folder)

    def trash(self) -> list:
        with file_reads(*self._args) as files:
            return files.bot_trash(self._bot)


def bot_post_attachments(db, workspace_id, agent_name, owner_email, room, reader, wanted) -> list:
    """The `files` of a bot's post as a person's message carries them (the web's
    use-chat-send.ts: fileId, filename, contentType, url), or FileRejected."""
    with file_reads(db, workspace_id) as files:
        found = files.post_attachments(agent_name, owner_email, wanted, room, reader)
    return [{"fileId": file.id, "filename": file.filename,
             "contentType": file.content_type or "application/octet-stream", "url": f"/v1/files/{file.id}"}
            for file in found]


# ---------------------------------------------------------------------------
# Files a message carries
# ---------------------------------------------------------------------------

def attached_items(db, workspace_id, items: list, earlier) -> list:
    with file_reads(db, workspace_id) as files:
        return files.attached_items(items, earlier)


def attached_files(db, workspace_id, sender: str, reader, items: list) -> list:
    """Each attached file that goes with the message, opened: `.file`, `.name` (as it was sent) and `.load()`."""
    with file_reads(db, workspace_id) as files:
        return files.attached_files(sender, reader, items)


def recipient_reads(db, workspace_id, email: str, items) -> bool:
    with file_reads(db, workspace_id) as files:
        return files.recipient_reads(email, items)
