"""Bind the Files reads to a request's existing database session."""

from contextlib import contextmanager

from sqlalchemy import select

from app.business.files import FileReader, FileRejected, FilesPort, readable_statuses
from app.models import FileRecord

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
    return FileReader(viewer.kind, viewer.email, viewer.role, viewer.agent_name, viewer.owner_email)


def rejection_status(exc: FileRejected) -> int:
    return _STATUS[exc.reason]


def file_workspace(db, file_id: str, *, trashed: bool = False):
    """The Workspace a file id belongs to, found before the caller is known; None
    when no record in a state the read opens has that id."""
    record = db.execute(select(FileRecord).where(FileRecord.id == file_id)).scalar_one_or_none()
    if record is None or record.status not in readable_statuses(trashed):
        return None
    return str(record.workspace_id)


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
    with file_reads(db, workspace_id) as files:
        return files.bot_read(files.bot_reader(agent_name, owner_email), file_id, path)


class BotListing:
    """What workspace_list_files lists, read when the tool asks for it."""

    def __init__(self, db, workspace_id, agent_name, owner_email):
        self._args = db, workspace_id
        self._bot = agent_name, owner_email

    def files(self, folder: str) -> list:
        with file_reads(*self._args) as files:
            return files.bot_files(files.bot_reader(*self._bot), folder)

    def trash(self) -> list:
        with file_reads(*self._args) as files:
            return files.bot_trash(files.bot_reader(*self._bot))


def bot_post_attachments(db, workspace_id, agent_name, owner_email, room, reader, wanted) -> list:
    """The `files` of a bot's post, or files_write.Refused."""
    try:
        with file_reads(db, workspace_id) as files:
            return files.post_attachments(files.bot_reader(agent_name, owner_email), wanted, room, reader)
    except FileRejected as exc:
        raise _refused(exc) from exc


def file_content(db, workspace_id, file) -> bytes:
    with file_reads(db, workspace_id) as files:
        return files.content(file)


# ---------------------------------------------------------------------------
# Files a message carries
# ---------------------------------------------------------------------------

def attached_items(db, workspace_id, items: list, earlier) -> list:
    with file_reads(db, workspace_id) as files:
        return files.attached_items(items, earlier)


def attached_files(db, workspace_id, sender: str, reader, items: list) -> list:
    """(file, the name it was sent as) for each attached file that goes with the message."""
    with file_reads(db, workspace_id) as files:
        return [(found.file, found.name) for found in files.attached_files(sender, reader, items)]


def recipient_reads(db, workspace_id, email: str, items) -> bool:
    with file_reads(db, workspace_id) as files:
        return files.recipient_reads(email, items)
