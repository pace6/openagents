"""PostgreSQL file records and the access model's file facts, in the request's scope."""

from sqlalchemy import case, func, or_, select

from app.business.files import (
    AgentReader, FileReader, MachineReader, PersonReader, RightFact, RoomAudience, StorageUsage, reader_of,
)
from app.infrastructure.postgres.conversations import _scope_state
from app.models import FileRecord, Workspace, WorkspaceMember
from app.services.access_model import (
    Principal, _owner_principal, agent_usable_by, can_read_file, channel_participant_emails, explain,
    file_metadata_many, file_read_clause, filter_files, resource_for_channel, resource_for_file, resource_meta,
    role_for_email,
)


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
    def by_id(self, file_id):
        db, _ = _db()
        return db.execute(select(FileRecord).where(FileRecord.id == file_id)).scalar_one_or_none()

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
