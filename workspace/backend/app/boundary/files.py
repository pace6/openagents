"""Bind the Files reads to a request's existing database session."""

from contextlib import contextmanager

from app.business.files import FileReader, FileRejected, FilesPort, reader_of

_operations: FilesPort
_STATUS = {"missing": 404, "forbidden": 403, "invalid": 400}


def bind_files(operations: FilesPort, open_scope):
    global _operations, _open_scope
    _operations, _open_scope = operations, open_scope


@contextmanager
def file_reads(db, workspace_id):
    with _open_scope(db, workspace_id):
        yield _operations


def file_reader(viewer) -> FileReader:
    """The Files reader for a resolved caller (services/visibility.resolve_viewer)."""
    return reader_of(viewer.kind, email=viewer.email, role=viewer.role, agent_name=viewer.agent_name,
                     owner_email=viewer.owner_email)


def rejection_status(exc: FileRejected) -> int:
    return _STATUS[exc.reason]


def located_file(db, file_id: str, *, trashed: bool = False):
    """The record a file id names, found before the caller is known, or FileRejected.

    No Workspace is known yet, so the scope names none; the request keeps the
    record, and read_file decides on it once the caller is known.
    """
    with file_reads(db, None) as files:
        return files.locate(file_id, trashed=trashed)


# ---------------------------------------------------------------------------
# Bots
# ---------------------------------------------------------------------------

def _refused(exc: FileRejected):
    from app.services.files_write import Refused
    return Refused(_STATUS[exc.reason], exc.message)


def bot_file_rights(db, workspace_id, agent_name, owner_email):
    """The bot reader and `may(record, right)` for the file changes that still take a callable."""
    with file_reads(db, workspace_id) as files:
        bot = files.bot_reader(agent_name, owner_email)

    def may(record, right: str) -> bool:
        with file_reads(db, workspace_id) as files:
            return files.bot_may(bot, record, right)

    return bot, may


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

    def files(self, folder: str) -> list:
        with file_reads(*self._args) as files:
            return files.bot_files(self._bot, folder)

    def trash(self) -> list:
        with file_reads(*self._args) as files:
            return files.bot_trash(self._bot)


def bot_post_attachments(db, workspace_id, agent_name, owner_email, room, reader, wanted) -> list:
    """The `files` of a bot's post as a person's message carries them (the web's
    use-chat-send.ts: fileId, filename, contentType, url), or files_write.Refused."""
    try:
        with file_reads(db, workspace_id) as files:
            found = files.post_attachments(files.bot_reader(agent_name, owner_email), wanted, room, reader)
    except FileRejected as exc:
        raise _refused(exc) from exc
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
