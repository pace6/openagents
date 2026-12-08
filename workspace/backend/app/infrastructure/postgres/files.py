"""PostgreSQL file records and the access model's file facts, in the request's scope."""

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete, func, or_, select, update

from app.access import verify_workspace_access
from app.business.file_publications import PublicationRoom, TicketGrant
from app.business.files import (
    AgentReader, FileReader, FileRejected, MachineReader, PersonReader, RightFact, RoomAudience, StorageUsage,
    reader_of,
)
from app.infrastructure.postgres.conversations import _scope_state
from app.models import Channel, FileRecord, Node, ProjectPreviewTicket, User, Workspace, WorkspaceMember
from app.services.access_model import (
    Principal, _owner_principal, agent_usable_by, can_manage, can_read_file, can_view_channel,
    channel_participant_emails, explain, file_metadata_many, file_read_clause, filter_files, resource_for_channel,
    resource_for_file, resource_meta, role_for_email, workspace_human_roles,
)
from app.services.event_store import POSTED, AddressPair, EventMatch, EventStore, Latest, Order, Projection, Service

logger = logging.getLogger(__name__)


def _db():
    store = _scope_state.get().store
    return store.db, store.workspace_id


def _principal(reader, workspace_id) -> Principal:
    """A held reader is the access model's Principal itself, which keeps the group ids it read."""
    match reader:
        case Principal():
            return reader
        case PersonReader(email=email, role=role):
            return Principal("human", email=email, role=role, workspace_id=workspace_id)
        case AgentReader(agent_name=name, owner_email=owner):
            return Principal("agent", agent_name=name, owner_email=owner, workspace_id=workspace_id)
        case MachineReader(agent_name=name):
            return Principal("machine", agent_name=name, workspace_id=workspace_id)
    raise TypeError(f"Not a file reader: {reader!r}")


def _reader(principal: Principal) -> FileReader:
    return reader_of(principal.kind, email=principal.email, role=principal.role, agent_name=principal.agent_name,
                     owner_email=principal.owner_email)


class PostgresFileRecords:
    def workspace_id(self):
        return str(_db()[1])

    def in_folder(self, path):
        db, workspace = _db()
        return list(db.execute(select(FileRecord).where(
            FileRecord.workspace_id == workspace, FileRecord.status == "active",
            # autoescape: `startswith` compiles to LIKE, where `_` matches any
            # single character — and "uploaded_files/" is a real folder here.
            FileRecord.filename.startswith(f"{path}/", autoescape=True),
        )).scalars().all())

    def folder_named(self, path):
        if not path:
            return None
        db, workspace = _db()
        # Compared with `=`, not LIKE: SQLite's LIKE ignores letter case.
        if db.execute(select(FileRecord.id).where(
                FileRecord.workspace_id == workspace, FileRecord.status == "active",
                func.substr(FileRecord.filename, 1, len(path) + 1) == f"{path}/").limit(1)).first():
            return path
        hit = db.execute(select(FileRecord.filename).where(
            FileRecord.workspace_id == workspace, FileRecord.status == "active",
            func.lower(FileRecord.filename).startswith(f"{path.lower()}/", autoescape=True)).limit(1)).scalar()
        return hit[:len(path)] if hit else None

    def at(self, path):
        db, workspace = _db()
        return db.execute(select(FileRecord).where(
            FileRecord.workspace_id == workspace, FileRecord.filename == path, FileRecord.status == "active",
        )).scalars().all()

    def active_names(self):
        db, workspace = _db()
        return set(db.execute(select(FileRecord.filename).where(
            FileRecord.workspace_id == workspace, FileRecord.status == "active",
        )).scalars().all())

    def add(self, file, *, flush):
        db, workspace = _db()
        record = FileRecord(id=file.id, workspace_id=str(workspace), filename=file.filename,
                            content_type=file.content_type, size=file.size, storage_key=file.storage_key,
                            uploaded_by=file.uploaded_by, channel_name=file.channel_name, owner=file.owner,
                            visibility=file.visibility)
        db.add(record)
        if flush:
            db.flush()
        return record

    def save(self, file):
        # A record the operation loaded is in the session: its changes are staged already.
        _db()[0].add(file)

    def remove(self, file):
        _db()[0].delete(file)

    def replace_content(self, file, old_key, new_key, size):
        db, _ = _db()
        changed = db.execute(update(FileRecord).where(
            FileRecord.id == file.id, FileRecord.storage_key == old_key,
            FileRecord.status == "active", FileRecord.filename == file.filename,
        ).values(storage_key=new_key, size=size))
        return bool(changed.rowcount)

    def make_public(self, file):
        """Issues' publish of an attached file, staged in Issues' unit of work."""
        file.visibility = "public"

    def by_id(self, file_id):
        db, _ = _db()
        return db.execute(select(FileRecord).where(FileRecord.id == file_id)).scalar_one_or_none()

    def lock(self, file_id):
        db, _ = _db()
        return db.execute(select(FileRecord).where(FileRecord.id == file_id).with_for_update()).scalar_one_or_none()

    def get(self, file_id):
        db, workspace = _db()
        record = db.get(FileRecord, file_id)
        return record if record is not None and str(record.workspace_id) == str(workspace) else None

    def active(self, file_id):
        db, workspace = _db()
        return db.execute(select(FileRecord).where(
            FileRecord.id == file_id, FileRecord.workspace_id == workspace, FileRecord.status == "active",
        )).scalar_one_or_none()

    def at_path(self, path):
        db, workspace = _db()
        return db.execute(select(FileRecord).where(
            FileRecord.filename == path, FileRecord.workspace_id == workspace, FileRecord.status == "active",
        ).limit(1)).scalars().first()

    def page(self, reader, query):
        db, workspace = _db()
        statement = select(FileRecord).where(FileRecord.workspace_id == workspace, FileRecord.status == query.status)
        if query.channel_name:
            statement = statement.where(FileRecord.channel_name == query.channel_name)
        if query.uploaded_by:
            statement = statement.where(FileRecord.uploaded_by == query.uploaded_by)
        statement = statement.order_by(FileRecord.created_at.desc())
        # The read clause runs in SQL, before counting and paging.
        statement = statement.where(file_read_clause(db, workspace, _principal(reader, workspace)))
        total = db.execute(select(func.count()).select_from(statement.order_by(None).subquery())).scalar()
        return db.execute(statement.offset(query.offset).limit(query.limit)).scalars().all(), total

    def under(self, reader, folder):
        db, workspace = _db()
        statement = select(FileRecord).where(FileRecord.workspace_id == workspace, FileRecord.status == "active")
        if folder:
            # autoescape: `startswith` compiles to LIKE, where `_` matches any
            # single character — and "uploaded_files/" is a real folder here.
            statement = statement.where(FileRecord.filename.startswith(f"{folder}/", autoescape=True))
        return db.execute(statement.where(
            file_read_clause(db, workspace, _principal(reader, workspace)))).scalars().all()

    def trashed(self):
        db, workspace = _db()
        return list(db.execute(select(FileRecord).where(
            FileRecord.workspace_id == workspace, FileRecord.status == "deleted",
        )).scalars().all())

    def bot_reach(self, bot, status, folder, by_name):
        db, workspace = _db()
        principal = _principal(bot, workspace)
        reach = [file_read_clause(db, workspace, principal)]
        owner = _owner_principal(db, workspace, principal)
        if owner is not None:
            reach.append(file_read_clause(db, workspace, owner))
        statement = select(FileRecord).where(
            FileRecord.workspace_id == workspace, FileRecord.status == status, or_(*reach))
        if folder:
            statement = statement.where(FileRecord.filename.startswith(f"{folder}/", autoescape=True))
        order = (FileRecord.filename, FileRecord.id) if by_name else (FileRecord.id,)
        return list(db.scalars(statement.order_by(*order)))

    def usage(self):
        db, workspace = _db()
        active, trash = db.execute(
            select(
                func.coalesce(func.sum(case((FileRecord.status == "active", FileRecord.size), else_=0)), 0),
                func.coalesce(func.sum(case((FileRecord.status == "deleted", FileRecord.size), else_=0)), 0),
            ).where(FileRecord.workspace_id == workspace)
        ).one()
        return StorageUsage(int(active), int(trash))


class PostgresFilePlacement:
    """Where a bare name goes, by services/personal_files and services/chat_files unchanged."""

    def folder(self, reader, room, dm_with):
        from app.services.personal_files import default_file_folder
        db, workspace = _db()
        return default_file_folder(db, workspace, _principal(reader, workspace), room, dm_with)

    def free_path(self, folder, name):
        from app.services.chat_files import free_path
        db, workspace = _db()
        return free_path(db, workspace, folder, name)


_NOTE_ERRORS = {410: "gone", 503: "unavailable"}


def _note_rejected(exc):
    """services/virtual_rooms' HTTP refusal as Files' refusal: 410 a gone room, 503 no room store."""
    if exc.status_code not in _NOTE_ERRORS:
        return exc
    return FileRejected(_NOTE_ERRORS[exc.status_code], str(exc.detail))


class AssistantNoteUploads:
    """An upload into an assistant note's room, by services/virtual_rooms unchanged."""

    def is_note_room(self, room):
        from app.services import virtual_rooms
        return virtual_rooms.is_assistant_room(room)

    def room(self, room, agent_name):
        from fastapi import HTTPException
        from app.services import virtual_rooms
        _, workspace = _db()
        try:
            return virtual_rooms.upload_room(workspace, room, agent_name)
        except HTTPException as exc:
            raise _note_rejected(exc) from exc

    def owner(self, room):
        from app.services import virtual_rooms
        _, workspace = _db()
        note = virtual_rooms.find(workspace, room, best_effort=True)
        return note.owner if note else None

    async def commit(self, note, storage_key):
        from fastapi import HTTPException
        from app import storage
        from app.services import virtual_rooms
        db, workspace = _db()
        try:
            await virtual_rooms.commit_upload(db, workspace, note, storage.get_file_store(), storage_key)
        except HTTPException as exc:
            raise _note_rejected(exc) from exc


class PostgresFileEvents:
    """FileEvents: a file event staged in the operation's unit of work when the event credential
    passes the existing Access rule (app.access, until Sharing/Workspace push 2 moves it), the
    check owned_change_recording makes for every recorded change."""

    def __init__(self, recording):
        # Business Logic's FileChangeRecording (owned_changes.FileChanges).
        self.recording = recording

    def stage(self, credential, change):
        db, workspace_id = _db()
        workspace = db.get(Workspace, workspace_id)
        # The request's Workspace token, else the shared Workspace credential as it is now.
        token = credential.token or workspace.password_hash
        if not verify_workspace_access(workspace, token, None, db=db, min_role="member"):
            logger.warning("Rejected change record for workspace %s", workspace.id)
            return False
        self.recording.stage_file_change(change)
        return True


class PostgresFileAccess:
    def hold(self, reader):
        _, workspace = _db()
        return _principal(reader, workspace)

    def readable(self, reader, file):
        db, workspace = _db()
        return can_read_file(db, workspace, _principal(reader, workspace), file)

    def visible(self, reader, files):
        db, workspace = _db()
        return filter_files(db, workspace, _principal(reader, workspace), files)

    def right(self, reader, file, right):
        db, workspace = _db()
        why = explain(db, _principal(reader, workspace), resource_for_file(file), right, workspace)
        return RightFact(why.allowed, why.reason == "inherited_from_owner")

    def manageable(self, reader, file):
        db, workspace = _db()
        return can_manage(db, _principal(reader, workspace), resource_for_file(file), workspace)

    def user_id(self, email):
        db, _ = _db()
        return db.scalars(select(User.id).where(User.email == email)).one()

    def credential_holds(self, credential, role):
        """The existing Access rule on the request's credentials, for the Workspace the request
        resolved (the session keeps that loaded row)."""
        db, workspace = _db()
        return verify_workspace_access(db.get(Workspace, workspace), credential.token, credential.authorization,
                                       db, min_role=role)

    def connection(self, token):
        """The unscoped connection a credential other than the shared Workspace credential names."""
        db, workspace = _db()
        found = db.get(Workspace, workspace)
        if found is None or token == found.password_hash:
            return None
        return db.scalar(select(Node.id).where(Node.workspace_id == found.id, Node.token == token,
                                               Node.scope_channel.is_(None)))

    def metadata(self, reader, files):
        db, workspace = _db()
        return file_metadata_many(db, workspace, _principal(reader, workspace), files)

    def file_metadata(self, reader, file):
        db, workspace = _db()
        return resource_meta(db, workspace, _principal(reader, workspace), resource_for_file(file))

    def bot_shared(self, agent_name):
        db, workspace = _db()
        usable = agent_usable_by(db, workspace, [agent_name]).get(agent_name) or {}
        return bool(usable.get("everyone") or usable.get("groups") or usable.get("people") or usable.get("agents"))

    def participant(self, address):
        db, workspace = _db()
        if address.startswith("human:") and "@" in address:
            return self.person(address[len("human:"):])
        if address.startswith("openagents:"):
            name = address[len("openagents:"):]
            member = db.execute(select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == workspace, WorkspaceMember.agent_name == name,
            )).scalar_one_or_none()
            if member is not None:
                return _reader(Principal("agent", agent_name=name, owner_email=member.owner_email))
        return None

    def person(self, email):
        db, workspace = _db()
        found = db.get(Workspace, workspace)
        return _reader(Principal("human", email=email, role=role_for_email(db, found, email) if found else None))

    def room_audience(self, room):
        db, workspace = _db()
        if resource_for_channel(room).visibility == "public":
            return RoomAudience(True)
        found = db.get(Workspace, workspace)
        owner = (room.owner_email or "").strip()
        emails = set(channel_participant_emails(db, room)) | ({owner.lower()} if owner else set())
        return RoomAudience(False, tuple(
            _reader(Principal("human", email=email, role=role_for_email(db, found, email))) for email in emails))


class PostgresPublicationRooms:
    """The facts of the room a new web project or live preview names."""

    def room(self, reader, name):
        db, workspace = _db()
        room = db.execute(select(Channel).where(Channel.workspace_id == workspace, Channel.name == name)
                          ).scalar_one_or_none()
        if room is None:
            return None
        if room.status == "deleted":
            # A deleted room has no visibility fact: Access is not asked, as before.
            return PublicationRoom(True, None)
        return PublicationRoom(False, can_view_channel(db, workspace, _principal(reader, workspace), room))

    def chat_has_message(self, first, second):
        db, workspace = _db()
        return bool(EventStore(db, str(workspace), Service()).read_events(
            AddressPair(first, second), Latest(1, Order.UNSORTED), EventMatch(type=POSTED), Projection.ID,
        ))


class PostgresPreviewTickets:
    """A web project preview's tickets, and the Workspace facts that rebuild a ticket's reader."""

    def issue(self, reader, record, seconds):
        db, workspace = _db()
        principal = _principal(reader, workspace)
        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        db.execute(delete(ProjectPreviewTicket).where(ProjectPreviewTicket.expires_at < now))
        db.add(ProjectPreviewTicket(
            id=hashlib.sha256(token.encode()).hexdigest(), file_id=record.id, storage_key=record.storage_key,
            principal={"kind": principal.kind, "email": principal.email, "agent_name": principal.agent_name},
            expires_at=now + timedelta(seconds=seconds)))
        return token

    def grant(self, token):
        db, _ = _db()
        ticket = db.get(ProjectPreviewTicket, hashlib.sha256(token.encode()).hexdigest())
        if ticket is None:
            return None
        p = ticket.principal
        return TicketGrant(ticket.file_id, ticket.storage_key,
                           ticket.expires_at.replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc),
                           p["kind"], p.get("email"), p.get("agent_name"))

    def workspace_open(self, workspace_id):
        db, _ = _db()
        found = db.get(Workspace, workspace_id)
        return found is not None and found.status != "deleted"

    def role(self, workspace_id, email):
        db, _ = _db()
        return workspace_human_roles(db, db.get(Workspace, workspace_id)).get(email)

    def agent_owner(self, workspace_id, agent_name):
        db, _ = _db()
        member = db.execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == db.get(Workspace, workspace_id).id, WorkspaceMember.agent_name == agent_name,
        )).scalar_one_or_none()
        return (member is not None, member.owner_email if member is not None else None)

    def readable(self, workspace_id, reader, record):
        db, _ = _db()
        workspace = str(db.get(Workspace, workspace_id).id)
        return can_read_file(db, workspace, _principal(reader, workspace), record)
