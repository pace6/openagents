"""Artifact and public-link persistence in the operation's session."""

from copy import deepcopy
from datetime import datetime, timezone
import logging
import mimetypes
import secrets
import uuid
from urllib.parse import quote

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.business.approval_policy import normalize_email
from app.business.knowledge import KnowledgePort
from app.business.public_shares import (
    ArtifactUnreadable, FileArtifact, KnowledgeArtifact, PublicLink, PublicLinkCollision, PublicLinkIdentity, SnapshotKeys,
)
from app.config import config
from app.infrastructure.postgres.access import workspace_access_snapshot
from app.infrastructure.postgres.conversations import PostgresUnitOfWork, _scope_state
from app.models import Channel, FileRecord, PublicShare, Workspace, WorkspaceMember
from app.infrastructure.postgres.access_resources import (
    Principal,
    can_manage,
    can_read_file,
    resource_for_file,
    workspace_human_role,
)
from app.services.web_project_archive import InvalidProjectArchive, open_archive, valid_path
from app.infrastructure.postgres.access_identity import resolve_workspace
from app.storage import get_file_store


logger = logging.getLogger("app.services.public_shares")
token_logger = logging.getLogger("app.routers.public_shares")


def _db():
    return _scope_state.get().store.db


class PostgresPublicShareWork(PostgresUnitOfWork):
    def commit(self):
        try:
            super().commit()
        except IntegrityError as exc:
            raise PublicLinkCollision from exc


class PostgresArtifactActor:
    def __init__(self, principal: Principal, knowledge: KnowledgePort):
        self.principal = principal
        self.knowledge = knowledge
        self.kind = principal.kind
        self.email = principal.email
        self.agent_name = principal.agent_name

    def may_read(self, located):
        if isinstance(located.artifact, KnowledgeArtifact):
            return self.knowledge.readable(self.principal, located.artifact)
        return can_read_file(_db(), located.workspace_id, self.principal, located.artifact)

    def may_manage(self, located):
        if isinstance(located.artifact, KnowledgeArtifact):
            return self.knowledge.manageable(self.principal, located.artifact)
        return can_manage(_db(), self.principal, resource_for_file(located.artifact), located.workspace_id)


class PostgresPublicArtifacts:
    def __init__(self, knowledge: KnowledgePort):
        self.knowledge_reads = knowledge

    def workspace_by_network(self, network):
        row = resolve_workspace(_db(), network)
        return workspace_access_snapshot(row) if row is not None else None

    def workspace(self, key):
        row = _db().get(Workspace, key)
        return workspace_access_snapshot(row) if row is not None else None

    def file(self, key):
        row = _db().get(FileRecord, key)
        if row is not None:
            return FileArtifact(row.id, str(row.workspace_id), row.status, row.filename, row.content_type, row.size,
                                row.storage_key, row.visibility, row.owner, row.uploaded_by, row.channel_name)

    def knowledge(self, key):
        row = self.knowledge_reads.artifact(key)
        if row is not None:
            return KnowledgeArtifact(row.id, str(row.workspace_id), row.status, row.title, row.slug, row.visibility,
                                     row.owner, row.created_by)

    def room_exists(self, workspace, room):
        return _db().execute(select(Channel).where(
            Channel.workspace_id == workspace, Channel.name == room, Channel.status != "deleted",
        )).scalar_one_or_none() is not None

    def caller(self):
        return PostgresArtifactActor(_scope_state.get().store.authority.principal, self.knowledge_reads)

    def member(self, workspace, email):
        email = normalize_email(email)
        if not email:
            return None
        role = workspace_human_role(_db(), workspace, email)
        if not role:
            return None
        principal = Principal("human", email=email, role=role, workspace_id=str(workspace.id))
        return PostgresArtifactActor(principal, self.knowledge_reads)

    def agent(self, workspace, agent):
        row = _db().execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace, WorkspaceMember.agent_name == agent,
        )).scalar_one_or_none()
        principal = Principal("agent", agent_name=agent, workspace_id=workspace,
                              owner_email=row.owner_email if row else None)
        return PostgresArtifactActor(principal, self.knowledge_reads)


class PostgresPublicLinks:
    @staticmethod
    def _value(row):
        _scope_state.get().public_link_rows[row.id] = row
        return PublicLink(row.id, str(row.workspace_id), row.resource_kind, row.resource_id, row.token, row.created_by,
                          row.title, row.content_type, row.size, row.storage_key, deepcopy(row.assets), row.entrypoint,
                          row.expires_at, row.created_at, row.snapshot_at, row.revoked_at)

    def current(self, kind, key):
        row = _db().scalars(select(PublicShare).where(
            PublicShare.resource_kind == kind, PublicShare.resource_id == str(key), PublicShare.revoked_at.is_(None),
        ).order_by(PublicShare.created_at.desc())).first()
        return self._value(row) if row is not None else None

    def by_token(self, token):
        row = _db().execute(select(PublicShare).where(PublicShare.token == token)).scalar_one_or_none()
        return self._value(row) if row is not None else None

    def new(self, located):
        return PublicLinkIdentity(str(uuid.uuid4()), located.workspace_id, located.kind, located.artifact.id,
                                  secrets.token_urlsafe(24))

    def lock_retiring(self, link):
        _db().execute(select(PublicShare.id).where(PublicShare.id == link.id).with_for_update(key_share=True)).scalar_one()

    def retire(self, link, stamp):
        _scope_state.get().public_link_rows[link.id].revoked_at = stamp
        _db().flush()

    def stage_snapshot(self, link, snapshot, keys, *, creator, expiry, stamp, approval):
        existing = isinstance(link, PublicLink)
        row = (_scope_state.get().public_link_rows[link.id] if existing else PublicShare(
            id=link.id, workspace_id=link.workspace_id, resource_kind=link.resource_kind,
            resource_id=link.resource_id, token=link.token,
        ))
        row.storage_key = keys.content
        row.assets = keys.assets
        row.title = snapshot.title
        row.content_type = snapshot.content_type
        row.size = len(snapshot.data)
        row.snapshot_at = stamp
        row.entrypoint = snapshot.entrypoint
        row.created_by = creator
        row.expires_at = expiry
        if approval:
            row.approval_id = approval
        if not existing:
            _db().add(row)
        return self._value(row)

    def flush_approval(self):
        db = _db()
        try:
            with db.begin_nested():
                db.flush()
        except IntegrityError as exc:
            raise PublicLinkCollision from exc

    def refresh(self, link):
        row = _scope_state.get().public_link_rows[link.id]
        _db().refresh(row)
        return self._value(row)

    def revoke(self, kind, keys, when):
        ids = [str(key) for key in keys if key]
        if ids:
            _db().execute(update(PublicShare).where(
                PublicShare.resource_kind == kind, PublicShare.resource_id.in_(ids), PublicShare.revoked_at.is_(None),
            ).values(revoked_at=when))

    def relocate_files(self, old_keys, new_key):
        ids = [str(key) for key in old_keys if key]
        if not ids:
            return
        rows = _db().scalars(select(PublicShare).where(
            PublicShare.resource_kind == "file", PublicShare.resource_id.in_(ids), PublicShare.revoked_at.is_(None),
        ).order_by(PublicShare.created_at.desc())).all()
        for index, link in enumerate(rows):
            if index == 0:
                link.resource_id = str(new_key)
            else:
                link.revoked_at = datetime.now(timezone.utc)


class StoredPublicImages:
    def __init__(self, store):
        self.store = store

    def read_image(self, image):
        try:
            return self.store.read(image.storage_key)
        except Exception:
            return None


class StoredPublicCopies:
    def __init__(self, knowledge: KnowledgePort):
        self.knowledge = knowledge

    def read_artifact(self, located):
        artifact = located.artifact
        if isinstance(artifact, KnowledgeArtifact):
            return self.knowledge.body(artifact.id).encode("utf-8")
        store = get_file_store()
        try:
            return store.read(artifact.storage_key)
        except Exception as exc:
            logger.warning("Public share: could not read %s", artifact.storage_key, exc_info=True)
            raise ArtifactUnreadable("The file's data could not be read") from exc

    def prepare_images(self):
        return StoredPublicImages(get_file_store())

    def read_snapshot(self, key):
        try:
            return get_file_store().read(key)
        except Exception:
            token_logger.warning("Public share: could not read %s", key, exc_info=True)
            return None

    def write_snapshot(self, link, snapshot):
        store = get_file_store()
        folder = f"public-shares/{link.id}-{uuid.uuid4().hex[:12]}"
        content = store.save(str(link.workspace_id), folder, "content", snapshot.data)
        assets = []
        for index, image in enumerate(snapshot.images):
            key = store.save(str(link.workspace_id), folder, f"asset-{index}", image.data)
            assets.append({"filename": image.filename, "content_type": image.content_type, "storage_key": key})
        return SnapshotKeys(content, assets or None)

    def delete_objects(self, keys):
        store = get_file_store()
        for key in keys:
            if not key:
                continue
            try:
                store.delete(key)
            except Exception:
                logger.warning("Public share: could not delete %s", key, exc_info=True)


class StoredPublicShareArchive:
    def entrypoint(self, data):
        try:
            archive, manifest = open_archive(data)
        except InvalidProjectArchive:
            return None
        with archive:
            return manifest["entrypoint"]

    def asset(self, data, path):
        if not valid_path(path):
            return None
        try:
            archive, _ = open_archive(data)
        except InvalidProjectArchive:
            return None
        with archive:
            try:
                content = archive.read(path)
            except KeyError:
                return None
        mime = "text/javascript" if path.endswith((".js", ".mjs")) else mimetypes.guess_type(path)[0] or "application/octet-stream"
        return content, mime


class WorkspacePublicShareAddress:
    def url(self, token):
        if config.SHARE_CONTENT_HOST:
            return f"https://{config.SHARE_CONTENT_HOST}/{token}"
        return f"{config.FRONTEND_BASE_URL.rstrip('/')}/share/artifact/{token}"

    def render_url(self, token, entrypoint):
        if config.SHARE_CONTENT_HOST and entrypoint:
            return f"https://{config.SHARE_CONTENT_HOST}/v1/public/shares/{token}/site/{quote(entrypoint, safe='/')}"
        return None
