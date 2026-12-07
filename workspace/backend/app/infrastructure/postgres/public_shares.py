"""Artifact, approval and public-link persistence in the operation's session."""

from datetime import datetime, timezone
import logging
import mimetypes
import secrets
import uuid
from urllib.parse import quote

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.business.approval_cards import STATUS_PENDING, serialize
from app.business.approval_policy import normalize_email
from app.business.public_shares import ArtifactUnreadable, PublicLinkCollision, REQUEST_KIND, SnapshotKeys
from app.config import config
from app.infrastructure.postgres.approvals import agent_owner_email
from app.infrastructure.postgres.conversations import PostgresUnitOfWork, _scope_state
from app.models import ApprovalRequest, Channel, FileRecord, KnowledgeEntry, PublicShare, Workspace, WorkspaceMember
from app.services.access_model import (
    Principal, can_manage, can_read_file, can_read_knowledge, resource_for_file, resource_for_knowledge,
    workspace_human_role,
)
from app.services.knowledge_body import read as read_knowledge_body
from app.services.web_project_archive import InvalidProjectArchive, open_archive, valid_path
from app.services.workspace_directory import resolve_workspace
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
    def __init__(self, principal: Principal):
        self.principal = principal
        self.kind = principal.kind
        self.email = principal.email
        self.agent_name = principal.agent_name

    def may_read(self, located):
        read = can_read_file if located.kind == "file" else can_read_knowledge
        return read(_db(), located.workspace_id, self.principal, located.row)

    def may_manage(self, located):
        resource = resource_for_file(located.row) if located.kind == "file" else resource_for_knowledge(located.row)
        return can_manage(_db(), self.principal, resource, located.workspace_id)


class PostgresPublicArtifacts:
    def workspace_by_network(self, network):
        return resolve_workspace(_db(), network)

    def workspace(self, key):
        return _db().get(Workspace, key)

    def artifact(self, key, kind):
        if kind == "file":
            return _db().get(FileRecord, key)
        if kind == "knowledge":
            return _db().get(KnowledgeEntry, key)
        return None

    def image(self, key):
        return _db().get(FileRecord, key)

    def room_exists(self, workspace, room):
        return _db().execute(select(Channel).where(
            Channel.workspace_id == workspace, Channel.name == room, Channel.status != "deleted",
        )).scalar_one_or_none() is not None

    def caller(self):
        return PostgresArtifactActor(_scope_state.get().store.authority.principal)

    def member(self, workspace, email):
        email = normalize_email(email)
        if not email:
            return None
        role = workspace_human_role(_db(), workspace, email)
        return PostgresArtifactActor(Principal("human", email=email, role=role, workspace_id=str(workspace.id))) if role else None

    def agent(self, workspace, agent):
        row = _db().execute(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace, WorkspaceMember.agent_name == agent,
        )).scalar_one_or_none()
        return PostgresArtifactActor(Principal("agent", agent_name=agent, workspace_id=workspace,
                                              owner_email=row.owner_email if row else None))


class PostgresPublicLinks:
    def current(self, kind, key):
        return _db().scalars(select(PublicShare).where(
            PublicShare.resource_kind == kind, PublicShare.resource_id == str(key), PublicShare.revoked_at.is_(None),
        ).order_by(PublicShare.created_at.desc())).first()

    def by_token(self, token):
        return _db().execute(select(PublicShare).where(PublicShare.token == token)).scalar_one_or_none()

    def new(self, located):
        return PublicShare(id=str(uuid.uuid4()), workspace_id=located.workspace_id,
                           resource_kind=located.kind, resource_id=str(located.row.id), token=secrets.token_urlsafe(24))

    def lock_retiring(self, link):
        _db().execute(select(PublicShare.id).where(PublicShare.id == link.id).with_for_update(key_share=True)).scalar_one()

    def retire(self, link, stamp):
        link.revoked_at = stamp
        _db().flush()

    def stage_snapshot(self, link, snapshot, keys, *, fresh, creator, expiry, stamp, approval):
        link.storage_key = keys.content
        link.assets = keys.assets
        link.title = snapshot.title
        link.content_type = snapshot.content_type
        link.size = len(snapshot.data)
        link.snapshot_at = stamp
        link.entrypoint = snapshot.entrypoint
        link.created_by = creator
        link.expires_at = expiry
        if approval:
            link.approval_id = approval
        if fresh:
            _db().add(link)

    def flush_approval(self):
        db = _db()
        try:
            with db.begin_nested():
                db.flush()
        except IntegrityError as exc:
            raise PublicLinkCollision from exc

    def refresh(self, link):
        _db().refresh(link)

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


class StoredPublicCopies:
    def read_artifact(self, located):
        if located.kind == "knowledge":
            return read_knowledge_body(_db(), located.row.id).encode("utf-8")
        store = get_file_store()
        try:
            return store.read(located.row.storage_key)
        except Exception as exc:
            logger.warning("Public share: could not read %s", located.row.storage_key, exc_info=True)
            raise ArtifactUnreadable("The file's data could not be read") from exc

    def read_image(self, image):
        try:
            return get_file_store().read(image.storage_key)
        except Exception:
            return None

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


class PostgresPublicShareApprovals:
    def pending(self, located, room):
        return _db().scalars(select(ApprovalRequest).where(
            ApprovalRequest.workspace_id == located.workspace_id, ApprovalRequest.channel_name == room,
            ApprovalRequest.kind == REQUEST_KIND, ApprovalRequest.status == STATUS_PENDING,
            ApprovalRequest.policy_requirements["share_artifact_id"].as_string() == str(located.row.id),
        )).first()

    def create(self, workspace, draft):
        db = _db()
        request = ApprovalRequest(workspace_id=workspace, channel_name=draft.room, requested_by=draft.agent,
                                  kind=REQUEST_KIND, action=draft.action, details=draft.details,
                                  risk="medium", required_role="any", assignee_email=None, status=STATUS_PENDING,
                                  policy_requirements=draft.requirements)
        db.add(request)
        db.flush()
        return request

    def agent_owner(self, workspace, agent):
        return agent_owner_email(_db(), workspace, agent)

    def receipt(self, approval):
        return serialize(approval, owner_email=self.agent_owner(approval.workspace_id, approval.requested_by))

    def save_receipt(self, approval, event, *, decision):
        if decision:
            approval.resolution_event_id = event
        else:
            approval.request_event_id = event

    def flush(self):
        _db().flush()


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
