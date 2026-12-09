"""Public links to saved copies of individual workspace artifacts."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import re
from typing import ClassVar, Literal, Protocol

from app.business.access import DecisionActor, SharedEventAccess, WorkspaceAccessSnapshot
from app.business.approval_cards import STATUS_APPROVED, request_text, resolution_text, serialize
from app.business.approval_policy import normalize_email
from app.business.approvals import PublicArtifactApproval, PublicArtifactApprovalDraft, PublicArtifactApprovalStaging
from app.business.conversations import UnitOfWork
from app.business.notifications import NotificationDraft, NotificationStaging
from app.business.shared_facts import Rooms
from app.business.sharing import ApprovalPostDraft, SharingDecisionRefused, SharingMessages, stage_sharing_message


ArtifactKind = Literal["file", "knowledge"]
KINDS = ("file", "knowledge")
WEB_PROJECT_TYPE = "application/vnd.openagents.web-project+zip"
LIVE_PREVIEW_TYPE = "application/vnd.openagents.live-preview+json"
ASSET_SCHEME = "oa-share-asset:"
MAX_ASSETS = 20
MAX_ASSET_BYTES = 10 * 1024 * 1024
GONE = "This link is no longer available"
UNREADABLE_COPY = "The shared copy could not be read"

# Recognize workspace file URLs and the bare upload ids used in chat markdown.
_FILE_REF = re.compile(r"(?:(?:https?://[^\s\"')]*?)?/(?:v1/files|[A-Za-z0-9_-]+/files)/)?([0-9a-fA-F-]{36})(?:/content|/raw)?(?:\?[^\s\"')]*)?")
_MD_IMAGE = re.compile(r"(!\[[^\]]*\]\()\s*<?([^)\s>]+)>?((?:\s+\"[^\"]*\")?\s*\))")
_HTML_IMAGE = re.compile(r"(<img\b[^>]*?\bsrc=[\"'])([^\"']+)([\"'])", re.I)
_CODE = re.compile(r"(```.*?```|~~~.*?~~~|`[^`\n]*`)", re.S)


class PublicShareRefused(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class ArtifactUnreadable(RuntimeError):
    pass


class PublicLinkCollision(RuntimeError):
    pass


@dataclass(frozen=True)
class FileArtifact:
    kind: ClassVar[Literal["file"]] = "file"
    id: str
    workspace_id: str
    status: str | None
    filename: str | None
    content_type: str | None
    size: int | None
    storage_key: str
    visibility: str | None
    owner: str | None
    uploaded_by: str | None
    channel_name: str | None


@dataclass(frozen=True)
class KnowledgeArtifact:
    kind: ClassVar[Literal["knowledge"]] = "knowledge"
    id: str
    workspace_id: str
    status: str | None
    title: str | None
    slug: str | None
    visibility: str | None
    owner: str | None
    created_by: str | None


Artifact = FileArtifact | KnowledgeArtifact


class ArtifactActor(Protocol):
    kind: str
    email: str | None
    agent_name: str | None

    def may_read(self, located: "LocatedArtifact") -> bool: ...

    def may_manage(self, located: "LocatedArtifact") -> bool: ...


@dataclass(frozen=True)
class LocatedArtifact:
    workspace: WorkspaceAccessSnapshot
    artifact: Artifact

    @property
    def kind(self) -> ArtifactKind:
        return self.artifact.kind

    @property
    def workspace_id(self) -> str:
        return self.workspace.id


@dataclass(frozen=True)
class PublicShareRequest:
    room: str
    source_agent: str | None
    expires_at: datetime | None
    reason: str | None
    requester_email: str | None


@dataclass(frozen=True)
class EmbeddedImage:
    filename: str
    content_type: str
    data: bytes


@dataclass(frozen=True)
class ShareSnapshot:
    title: str
    content_type: str
    data: bytes
    images: list[EmbeddedImage]
    entrypoint: str | None


@dataclass(frozen=True)
class SnapshotKeys:
    content: str
    assets: list[dict] | None

    def all(self) -> list[str]:
        return [self.content, *(asset["storage_key"] for asset in self.assets or ())]


@dataclass(frozen=True)
class PublicLinkIdentity:
    id: str
    workspace_id: str
    resource_kind: ArtifactKind
    resource_id: str
    token: str


@dataclass(frozen=True)
class PublicLink(PublicLinkIdentity):
    created_by: str | None
    title: str
    content_type: str | None
    size: int | None
    storage_key: str
    assets: list[dict] | None
    entrypoint: str | None
    expires_at: datetime | None
    created_at: datetime | None
    snapshot_at: datetime | None
    revoked_at: datetime | None


class PublicArtifacts(Protocol):
    def workspace_by_network(self, network: str) -> WorkspaceAccessSnapshot | None: ...
    def workspace(self, key: str) -> WorkspaceAccessSnapshot | None: ...
    def file(self, key: str) -> FileArtifact | None: ...
    def knowledge(self, key: str) -> KnowledgeArtifact | None: ...
    def caller(self) -> ArtifactActor: ...
    def member(self, workspace: WorkspaceAccessSnapshot, email: str) -> ArtifactActor | None: ...
    def agent(self, workspace: str, agent: str) -> ArtifactActor: ...


class PublicLinks(Protocol):
    def current(self, kind: ArtifactKind, key: str) -> PublicLink | None: ...
    def by_token(self, token: str) -> PublicLink | None: ...
    def new(self, located: LocatedArtifact) -> PublicLinkIdentity: ...
    def lock_retiring(self, link: PublicLink) -> None: ...
    def retire(self, link: PublicLink, stamp: datetime) -> None: ...
    def stage_snapshot(self, link: PublicLinkIdentity, snapshot: ShareSnapshot, keys: SnapshotKeys, *,
                       creator: str, expiry: datetime | None, stamp: datetime, approval: str | None) -> PublicLink: ...
    def flush_approval(self) -> None: ...
    def refresh(self, link: PublicLink) -> PublicLink: ...
    def revoke(self, kind: ArtifactKind, keys: Iterable[str], when: datetime) -> None: ...
    def relocate_files(self, old_keys: Iterable[str], new_key: str) -> None: ...


class PublicImageCopies(Protocol):
    def read_image(self, image: FileArtifact) -> bytes | None: ...


class PublicCopies(Protocol):
    def read_artifact(self, located: LocatedArtifact) -> bytes: ...
    def prepare_images(self) -> PublicImageCopies: ...
    def read_snapshot(self, key: str) -> bytes | None: ...
    def write_snapshot(self, link: PublicLinkIdentity, snapshot: ShareSnapshot) -> SnapshotKeys: ...
    def delete_objects(self, keys: Iterable[str]) -> None: ...


class PublicShareAddress(Protocol):
    def url(self, token: str) -> str: ...
    def render_url(self, token: str, entrypoint: str | None) -> str | None: ...


class PublicShareArchive(Protocol):
    def entrypoint(self, data: bytes) -> str | None: ...
    def asset(self, data: bytes, path: str) -> tuple[bytes, str] | None: ...


@dataclass(frozen=True)
class ReadPublicMetadata:
    pass


@dataclass(frozen=True)
class ReadPublicContent:
    pass


@dataclass(frozen=True)
class ReadPublicAsset:
    index: int


@dataclass(frozen=True)
class ReadPublicSite:
    path: str


@dataclass(frozen=True)
class ReadPublicViewer:
    pass


@dataclass(frozen=True)
class ReadPublicInline:
    pass


TokenRead = ReadPublicMetadata | ReadPublicContent | ReadPublicAsset | ReadPublicSite | ReadPublicViewer | ReadPublicInline


@dataclass(frozen=True)
class PublicBytes:
    content: bytes
    filename: str
    content_type: str | None
    sandbox: bool = True


@dataclass(frozen=True)
class PublicViewer:
    link: PublicLink
    content: bytes | None


class PublicSharePort(Protocol):
    def locate(self, network: str, kind: str, key: str) -> LocatedArtifact: ...
    def read_public_share(self, located: LocatedArtifact) -> dict: ...
    def publish_public_share(self, located: LocatedArtifact, expiry: datetime | None) -> dict: ...
    def revoke_public_share(self, located: LocatedArtifact) -> dict: ...
    def request_public_share(self, located: LocatedArtifact, request: PublicShareRequest) -> dict: ...
    def read_token(self, token: str, query: TokenRead) -> dict | PublicBytes | PublicViewer: ...


class PublicLinkStaging(Protocol):
    def stage_revocation(self, kind: ArtifactKind, ids: Iterable[str]) -> None: ...
    def stage_file_relocation(self, old_ids: Iterable[str], new_id: str) -> None: ...


class PublicShareDecisionStaging(Protocol):
    def stage_public_share_decision(self, workspace: WorkspaceAccessSnapshot, request: PublicArtifactApproval,
                                    actor: DecisionActor) -> None: ...


class StagePublicLinks:
    def __init__(self, links: PublicLinks):
        self.links = links

    def stage_revocation(self, kind, ids):
        self.links.revoke(kind, ids, now())

    def stage_file_relocation(self, old_ids, new_id):
        self.links.relocate_files(old_ids, new_id)


def now() -> datetime:
    return datetime.now(timezone.utc)


def aware(when: datetime | None) -> datetime | None:
    return when.replace(tzinfo=timezone.utc) if when is not None and when.tzinfo is None else when


def basename(name: str | None) -> str:
    return (name or "file").rsplit("/", 1)[-1] or "file"


def artifact_title(located: LocatedArtifact) -> str:
    artifact = located.artifact
    if isinstance(artifact, FileArtifact):
        return basename(artifact.filename)
    return artifact.title or artifact.slug or "Document"


def is_markdown(content_type: str | None, name: str | None) -> bool:
    return "markdown" in (content_type or "") or (name or "").lower().endswith((".md", ".mdx", ".markdown"))


def is_html(content_type: str | None, name: str | None) -> bool:
    return "html" in (content_type or "") or (name or "").lower().endswith((".html", ".htm"))


def is_web_project(content_type: str | None) -> bool:
    return (content_type or "").startswith(WEB_PROJECT_TYPE)


def display_kind(link: PublicLink) -> str:
    content_type = (link.content_type or "").lower()
    name = (link.title or "").lower()
    if link.entrypoint:
        return "page"
    if is_web_project(link.content_type):
        return "none"
    if link.resource_kind == "knowledge" or is_markdown(content_type, name):
        return "markdown"
    if content_type in ("text/csv", "text/tab-separated-values") or name.endswith((".csv", ".tsv")):
        return "sheet"
    for media in ("image", "video", "audio"):
        if content_type.startswith(f"{media}/"):
            return media
    if "pdf" in content_type:
        return "pdf"
    if content_type.startswith("text/") or content_type == "application/json" or name.endswith((".json", ".txt", ".log", ".yaml", ".yml")):
        return "text"
    return "none"


class PublicShareOperations:
    def __init__(self, work: UnitOfWork, artifacts: PublicArtifacts, links: PublicLinks, copies: PublicCopies,
                 approvals: PublicArtifactApprovalStaging, archive: PublicShareArchive, address: PublicShareAddress,
                 messages: SharingMessages, credentials: SharedEventAccess, notifications: NotificationStaging,
                 rooms: Rooms):
        self.work = work
        self.artifacts = artifacts
        self.rooms = rooms
        self.links = links
        self.copies = copies
        self.approvals = approvals
        self.archive = archive
        self.address = address
        self.messages = messages
        self.credentials = credentials
        self.notifications = notifications

    def _artifact(self, workspace, kind, key):
        if kind == "file":
            artifact = self.artifacts.file(key)
        elif kind == "knowledge":
            artifact = self.artifacts.knowledge(key)
        else:
            return None
        if artifact is None or artifact.status != "active" or artifact.workspace_id != workspace.id:
            return None
        return LocatedArtifact(workspace, artifact)

    def locate(self, network, kind, key):
        if kind not in KINDS:
            raise PublicShareRefused(400, "kind must be file or knowledge")
        workspace = self.artifacts.workspace_by_network(network)
        located = self._artifact(workspace, kind, key) if workspace and workspace.status != "deleted" else None
        if located is None:
            raise PublicShareRefused(404, "Not found")
        return located

    def _require_read(self, located, actor):
        if not actor.may_read(located):
            raise PublicShareRefused(403, "No access to this artifact")

    @staticmethod
    def _person(actor):
        return actor.kind == "human" and bool(actor.email)

    def _creator_can_still_share(self, located, link):
        source = link.created_by or ""
        if not source.startswith("human:"):
            return False
        creator = self.artifacts.member(located.workspace, source[6:])
        return creator is not None and creator.may_manage(located)

    def _usable(self, located, link):
        return (link is not None and link.revoked_at is None
                and (link.expires_at is None or aware(link.expires_at) > now())
                and self._creator_can_still_share(located, link))

    def _share_receipt(self, link, manage):
        if link is None:
            return {"link": None, "can_manage": manage}
        body = {
            "active": True,
            "created_at": link.created_at.isoformat() if link.created_at else None,
            "snapshot_at": link.snapshot_at.isoformat() if link.snapshot_at else None,
            "expires_at": aware(link.expires_at).isoformat() if link.expires_at else None,
        }
        if manage:
            body.update({"token": link.token, "url": self.address.url(link.token), "created_by": link.created_by})
        return {"link": body, "can_manage": manage}

    def read_public_share(self, located):
        actor = self.artifacts.caller()
        self._require_read(located, actor)
        manage = self._person(actor) and actor.may_manage(located)
        link = self.links.current(located.kind, located.artifact.id)
        return self._share_receipt(link if self._usable(located, link) else None, manage)

    def _commit(self):
        self.work.write()
        self.work.commit()

    def publish_public_share(self, located, expiry):
        self.work.open()
        try:
            actor = self.artifacts.caller()
            self._require_read(located, actor)
            link = self._publish(located, actor, expiry)
        except Exception:
            self.work.rollback()
            raise
        return self._share_receipt(link, True)

    @staticmethod
    def _expiry(expiry):
        expiry = aware(expiry)
        if expiry is not None and expiry <= now():
            raise PublicShareRefused(400, "Choose an expiry date in the future")
        return expiry

    def _publish(self, located, creator, expiry, *, approval=None, agent=None):
        if not self._person(creator):
            raise PublicShareRefused(403, "Only a signed-in person can create a public link")
        if not creator.may_manage(located):
            raise PublicShareRefused(403, "Only the artifact's owner or an admin can create a public link")
        expiry = self._expiry(expiry)
        try:
            snapshot = self._prepare_snapshot(located, creator, agent)
        except ArtifactUnreadable as exc:
            raise PublicShareRefused(404, str(exc)) from exc

        link = self.links.current(located.kind, located.artifact.id)
        retiring = None
        if link is not None and not self._usable(located, link):
            revoked_at = now()
            if approval is None:
                self.links.retire(link, revoked_at)
            else:
                self.links.lock_retiring(link)
                retiring = link, revoked_at
            link = None
        target = link if link is not None else self.links.new(located)
        old_keys = SnapshotKeys(link.storage_key, link.assets).all() if link and link.storage_key else []
        keys = self.copies.write_snapshot(target, snapshot)
        stamp = now()
        if retiring is not None:
            self.links.retire(*retiring)
        link = self.links.stage_snapshot(target, snapshot, keys, creator=f"human:{creator.email}",
                                         expiry=expiry, stamp=stamp, approval=approval)
        try:
            if approval is None:
                self._commit()
            else:
                self.links.flush_approval()
        except PublicLinkCollision:
            if approval is None:
                self.work.rollback()
                self.copies.delete_objects(keys.all())
            winner = self.links.current(located.kind, located.artifact.id)
            if winner is None:
                raise PublicShareRefused(500, "Couldn't create the public link")
            return winner
        if approval is None:
            link = self.links.refresh(link)
            self.copies.delete_objects(old_keys)
        return link

    def _digest(self, located):
        return hashlib.sha256(self.copies.read_artifact(located)).hexdigest()

    def _prepare_snapshot(self, located, creator, agent):
        artifact = located.artifact
        is_file = isinstance(artifact, FileArtifact)
        content_type = artifact.content_type if is_file else "text/markdown"
        if is_file and content_type == LIVE_PREVIEW_TYPE:
            raise PublicShareRefused(400, "A live preview can't get a public link. Publish the site as a web project instead.")
        data = self.copies.read_artifact(located)
        title = artifact_title(located)
        content_type = content_type or "application/octet-stream"
        entrypoint = None
        if is_file:
            if is_web_project(content_type):
                entrypoint = self.archive.entrypoint(data)
                if entrypoint is None:
                    raise PublicShareRefused(400, "This web project's bundle is invalid")
            elif is_html(content_type, title):
                entrypoint = "index.html"
        images = []
        if is_markdown(content_type, title):
            text = self._embed_images(located, creator, agent, data.decode("utf-8", "replace"), images)
            data = text.encode("utf-8")
        return ShareSnapshot(title, content_type, data, images, entrypoint)

    def _embed_images(self, located, creator, agent, text, images):
        source = self.copies.prepare_images()
        by_file = {}

        def swap(url):
            match = _FILE_REF.fullmatch(url.strip())
            if not match:
                return url
            file_id = match.group(1).lower()
            if file_id in by_file:
                return f"{ASSET_SCHEME}{by_file[file_id]}"
            if len(images) >= MAX_ASSETS:
                return url
            image = self.artifacts.file(file_id)
            if (image is None or image.status != "active" or image.workspace_id != located.workspace_id
                    or not (image.content_type or "").startswith("image/") or (image.size or 0) > MAX_ASSET_BYTES):
                return url
            artifact = LocatedArtifact(located.workspace, image)
            if not creator.may_manage(artifact) or (agent is not None and not agent.may_read(artifact)):
                return url
            data = source.read_image(image)
            if data is None:
                return url
            by_file[file_id] = len(images)
            images.append(EmbeddedImage(basename(image.filename), image.content_type, data))
            return f"{ASSET_SCHEME}{by_file[file_id]}"

        def prose(part):
            part = _MD_IMAGE.sub(lambda match: match[1] + swap(match[2]) + match[3], part)
            return _HTML_IMAGE.sub(lambda match: match[1] + swap(match[2]) + match[3], part)

        return "".join(piece if index % 2 else prose(piece) for index, piece in enumerate(_CODE.split(text)))

    def revoke_public_share(self, located):
        self.work.open()
        try:
            actor = self.artifacts.caller()
            self._require_read(located, actor)
            if not self._person(actor) or not actor.may_manage(located):
                raise PublicShareRefused(403, "Only the artifact's owner or an admin can revoke a public link")
            self.links.revoke(located.kind, [located.artifact.id], now())
            self._commit()
        except Exception:
            self.work.rollback()
            raise
        return self._share_receipt(None, True)

    def request_public_share(self, located, query):
        self.work.open()
        try:
            actor = self.artifacts.caller()
            self._require_read(located, actor)
            room = query.room.strip()
            found = self.rooms.room(room)
            if found is None or found.status == "deleted":
                raise PublicShareRefused(404, "Thread not found")
            agent = actor.agent_name or query.source_agent
            if not agent:
                raise PublicShareRefused(400, "Only an agent files a request; a signed-in person creates the link directly")
            expiry = self._expiry(query.expires_at)
            request = self.approvals.pending(located.workspace_id, room, located.artifact.id)
            if request is None:
                request = self._record_request(located, room, agent, expiry, query.reason, query.requester_email)
            self._commit()
        except Exception:
            self.work.rollback()
            raise
        return self.approvals.receipt(request)

    def _record_request(self, located, room, agent, expiry, reason, requester_email):
        title = artifact_title(located)
        date = expiry.date().isoformat() if expiry else "never"
        details = [f'Anyone with the link will be able to view a copy of "{title}" as it is now, without signing in.',
                   f"Expires: {date}"]
        if (reason or "").strip():
            details.append(f"Reason given by {agent}: {reason.strip()[:500]}")
        wid = located.workspace_id
        owner = self.approvals.agent_owner(wid, agent)
        request = self.approvals.stage_request(wid, PublicArtifactApprovalDraft(
            room, agent, f"Create a public link to {title}", "\n".join(details), {
                "share_artifact_kind": located.kind, "share_artifact_id": located.artifact.id,
                "share_expires_at": expiry.isoformat() if expiry else None, "share_digest": self._digest(located),
            },
        ))
        source = f"openagents:{agent}"
        card = self.messages.prepare(located.workspace, ApprovalPostDraft(
            source, f"channel/{room}", "channel", {
                "content": request_text(request, requester_email), "message_type": "approval",
                "approval": serialize(request, owner_email=owner, requester_email=requester_email),
            }, {"approval_id": request.id},
        ))
        self.approvals.stage_change(request, {"request_event_id": card.id})
        if stage_sharing_message(self.credentials, self.messages, located.workspace, card, allow_refusal=True):
            self._commit()
        for person in {email for email in (normalize_email(requester_email), owner) if email}:
            self.notifications.notify(wid, NotificationDraft(
                source, request.action, f'{agent} asks to share "{title}" publicly.', priority="high",
                channel_name=room, reason="approval", recipient_email=person, kind="approval", action_ref=request.id,
            ))
        self.approvals.flush()
        return request

    def stage_public_share_decision(self, workspace, request, actor: DecisionActor):
        if request.status == STATUS_APPROVED:
            note = self._publish_requested_share(workspace, request, actor)
            self.approvals.stage_change(request, {"note": note})
            request = replace(request, note=note)
        message = self.messages.prepare(workspace, ApprovalPostDraft(
            f"human:{actor.id}", f"channel/{request.channel_name}", "channel", {
                "content": resolution_text(request, actor.label), "message_type": "chat", "sender_type": "human",
                "sender_name": actor.label, "sender_id": actor.id, "mentions": [request.requested_by],
                "approval": self.approvals.receipt(request),
            }, {"approval_id": request.id, "target_agents": [request.requested_by]},
        ))
        self.approvals.stage_change(request, {"resolution_event_id": message.id})
        stage_sharing_message(self.credentials, self.messages, workspace, message, approved_agent=request.requested_by)

    def _publish_requested_share(self, workspace, request, actor):
        policy = request.policy_requirements or {}
        approver = self.artifacts.member(workspace, actor.id) if "@" in (actor.id or "") else None
        if approver is None:
            raise SharingDecisionRefused(403, "Sign in as a workspace member to approve a public link")
        located = self._artifact(workspace, policy.get("share_artifact_kind"), policy.get("share_artifact_id"))
        if located is None:
            raise SharingDecisionRefused(404, "The artifact no longer exists")
        if not approver.may_manage(located):
            raise SharingDecisionRefused(403, "Only the artifact's owner or an admin can approve a public link")
        if policy.get("share_digest") and policy["share_digest"] != self._digest(located):
            raise SharingDecisionRefused(409, "The artifact changed after the agent asked. Reject this request and ask the agent again.")
        expiry = datetime.fromisoformat(policy["share_expires_at"]) if policy.get("share_expires_at") else None
        if expiry is not None and aware(expiry) <= now():
            raise SharingDecisionRefused(400, "The expiry the agent asked for has passed. Reject this request and ask again.")
        agent = self.artifacts.agent(located.workspace_id, request.requested_by)
        try:
            link = self._publish(located, approver, expiry, approval=request.id, agent=agent)
        except PublicShareRefused as exc:
            raise SharingDecisionRefused(exc.status, str(exc)) from exc
        return ((request.note or "") + f"\nPublic link: {self.address.url(link.token)}").strip()

    def _token_link(self, token):
        link = self.links.by_token(token)
        if link is None or link.revoked_at is not None:
            raise PublicShareRefused(404, GONE)
        if link.expires_at is not None and aware(link.expires_at) <= now():
            raise PublicShareRefused(404, "This link has expired")
        workspace = self.artifacts.workspace(link.workspace_id)
        located = self._artifact(workspace, link.resource_kind, link.resource_id) if workspace and workspace.status != "deleted" else None
        if located is None or not self._creator_can_still_share(located, link):
            raise PublicShareRefused(404, GONE)
        return link

    def _copy(self, key, error=UNREADABLE_COPY):
        data = self.copies.read_snapshot(key)
        if data is None:
            raise PublicShareRefused(404, error)
        return data

    def read_token(self, token, query):
        link = self._token_link(token)
        if isinstance(query, ReadPublicMetadata):
            return {"kind": link.resource_kind, "title": link.title, "filename": link.title,
                    "content_type": link.content_type, "size": link.size,
                    "shared_at": link.snapshot_at.isoformat() if link.snapshot_at else None,
                    "expires_at": aware(link.expires_at).isoformat() if link.expires_at else None,
                    "web_project": is_web_project(link.content_type),
                    "render_url": self.address.render_url(token, link.entrypoint),
                    "public_url": self.address.url(token)}
        if isinstance(query, ReadPublicAsset):
            assets = link.assets or []
            if query.index < 0 or query.index >= len(assets):
                raise PublicShareRefused(404, "Not found")
            asset = assets[query.index]
            return PublicBytes(self._copy(asset["storage_key"]), asset.get("filename") or f"image-{query.index}",
                               asset.get("content_type"))
        if isinstance(query, ReadPublicViewer):
            data = self._copy(link.storage_key, "") if display_kind(link) in ("markdown", "sheet", "text") else None
            return PublicViewer(link, data)
        inline = None
        if isinstance(query, ReadPublicInline):
            inline = display_kind(link)
            if inline not in ("image", "video", "audio", "pdf"):
                raise PublicShareRefused(404, "Not found")
        data = self._copy(link.storage_key)
        if isinstance(query, ReadPublicSite):
            if is_web_project(link.content_type):
                asset = self.archive.asset(data, query.path)
                if asset is not None:
                    content, mime = asset
                    return PublicBytes(content, query.path, mime)
            elif is_html(link.content_type, link.title) and query.path == "index.html":
                return PublicBytes(data, query.path, "text/html")
            raise PublicShareRefused(404, "Not found")
        filename = f"{link.title}.md" if link.resource_kind == "knowledge" and isinstance(query, ReadPublicContent) else link.title
        return PublicBytes(data, filename, link.content_type, sandbox=inline != "pdf")
