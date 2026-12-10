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

    # [DRIVEN-PORT]: ArtifactActor.may_read(located)
    def may_read(self, located: "LocatedArtifact") -> bool:
        """Concept: a person or agent acting on an artifact.
        Contract: answers whether this actor may read the located artifact under the File and Knowledge
        access rules.
        Not guaranteed: that the answer still holds at a later read.
        """

    # [DRIVEN-PORT]: ArtifactActor.may_manage(located)
    def may_manage(self, located: "LocatedArtifact") -> bool:
        """Concept: a person or agent acting on an artifact.
        Contract: answers whether this actor may manage the located artifact (its owner or an admin) under
        the File and Knowledge access rules.
        Not guaranteed: that the answer still holds at a later read.
        """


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
    # [DRIVEN-PORT]: PublicArtifacts.workspace_by_network(network)
    def workspace_by_network(self, network: str) -> WorkspaceAccessSnapshot | None:
        """Concept: the Workspaces, artifacts and actors a public link is checked against.
        Contract: returns the Workspace of the network name, deleted ones included, or None. No lock.
        """

    # [DRIVEN-PORT]: PublicArtifacts.workspace(key)
    def workspace(self, key: str) -> WorkspaceAccessSnapshot | None:
        """Concept: the Workspaces, artifacts and actors a public link is checked against.
        Contract: returns the Workspace with the id, deleted ones included, or None. No lock.
        """

    # [DRIVEN-PORT]: PublicArtifacts.file(key)
    def file(self, key: str) -> FileArtifact | None:
        """Concept: the Workspaces, artifacts and actors a public link is checked against.
        Contract: returns the file with the id, in any Workspace and status, or None. No lock.
        """

    # [DRIVEN-PORT]: PublicArtifacts.knowledge(key)
    def knowledge(self, key: str) -> KnowledgeArtifact | None:
        """Concept: the Workspaces, artifacts and actors a public link is checked against.
        Contract: returns the Knowledge entry with the id, in any Workspace and status, or None. No lock.
        """

    # [DRIVEN-PORT]: PublicArtifacts.caller()
    def caller(self) -> ArtifactActor:
        """Concept: the Workspaces, artifacts and actors a public link is checked against.
        Contract: returns the actor of the request's credential, a person or an agent.
        """

    # [DRIVEN-PORT]: PublicArtifacts.member(workspace, email)
    def member(self, workspace: WorkspaceAccessSnapshot, email: str) -> ArtifactActor | None:
        """Concept: the Workspaces, artifacts and actors a public link is checked against.
        Contract: returns the person as an actor with their current Workspace role; None for no email or no
        Workspace role. No lock.
        """

    # [DRIVEN-PORT]: PublicArtifacts.agent(workspace, agent)
    def agent(self, workspace: str, agent: str) -> ArtifactActor:
        """Concept: the Workspaces, artifacts and actors a public link is checked against.
        Contract: returns the named agent as an actor; an agent that is not a member is still returned,
        with no owner. No lock.
        """


class PublicLinks(Protocol):
    # [DRIVEN-PORT]: PublicLinks.current(kind, key)
    def current(self, kind: ArtifactKind, key: str) -> PublicLink | None:
        """Concept: the stored public links of artifacts.
        Contract: returns the newest unrevoked link of the artifact kind and id, in any Workspace, or None.
        No lock.
        Not guaranteed: that the link is unexpired or its creator may still share it.
        """

    # [DRIVEN-PORT]: PublicLinks.by_token(token)
    def by_token(self, token: str) -> PublicLink | None:
        """Concept: the stored public links of artifacts.
        Contract: returns the link with the token, revoked or not, or None. No lock.
        """

    # [DRIVEN-PORT]: PublicLinks.new(located)
    def new(self, located: LocatedArtifact) -> PublicLinkIdentity:
        """Concept: the stored public links of artifacts.
        Contract: returns a new link identity for the artifact, with a fresh id and an unguessable token.
        It stores nothing.
        """

    # [DRIVEN-PORT]: PublicLinks.lock_retiring(link)
    def lock_retiring(self, link: PublicLink) -> None:
        """Concept: the stored public links of artifacts.
        Contract: takes a key-share lock on the link's row until commit; it raises when the row is gone.
        """

    # [DRIVEN-PORT]: PublicLinks.retire(link, stamp)
    def retire(self, link: PublicLink, stamp: datetime) -> None:
        """Concept: the stored public links of artifacts.
        Contract: stages the link as revoked at the stamp and flushes. The caller owns commit.
        """

    # [DRIVEN-PORT]: PublicLinks.stage_snapshot(link, snapshot, keys, *, creator, expiry, stamp, approval)
    def stage_snapshot(self, link: PublicLinkIdentity, snapshot: ShareSnapshot, keys: SnapshotKeys, *,
                       creator: str, expiry: datetime | None, stamp: datetime, approval: str | None) -> PublicLink:
        """Concept: the stored public links of artifacts.
        Contract: stages the link, creating its row or updating it, with the snapshot's title, type, size,
        entrypoint and storage keys, the creator, expiry and snapshot stamp, and the approval id when one is
        given; returns the link. The caller owns commit.
        """

    # [DRIVEN-PORT]: PublicLinks.flush_approval()
    def flush_approval(self) -> None:
        """Concept: the stored public links of artifacts.
        Contract: flushes the staged link inside a savepoint; raises PublicLinkCollision when another link
        for the same artifact was created first. The caller owns commit.
        """

    # [DRIVEN-PORT]: PublicLinks.refresh(link)
    def refresh(self, link: PublicLink) -> PublicLink:
        """Concept: the stored public links of artifacts.
        Contract: returns the link as stored now.
        """

    # [DRIVEN-PORT]: PublicLinks.revoke(kind, keys, when)
    def revoke(self, kind: ArtifactKind, keys: Iterable[str], when: datetime) -> None:
        """Concept: the stored public links of artifacts.
        Contract: stages every unrevoked link of the kind and ids as revoked at the time. The caller owns
        commit.
        """

    # [DRIVEN-PORT]: PublicLinks.relocate_files(old_keys, new_key)
    def relocate_files(self, old_keys: Iterable[str], new_key: str) -> None:
        """Concept: the stored public links of artifacts.
        Contract: stages the newest unrevoked link of the old files to point at the new file and revokes
        the others. The caller owns commit.
        """


class PublicImageCopies(Protocol):
    # [DRIVEN-PORT]: PublicImageCopies.read_image(image)
    def read_image(self, image: FileArtifact) -> bytes | None:
        """Concept: the image files a public copy of a Markdown artifact embeds.
        Contract: returns the image file's bytes; None when it cannot be read.
        """


class PublicCopies(Protocol):
    # [DRIVEN-PORT]: PublicCopies.read_artifact(located)
    def read_artifact(self, located: LocatedArtifact) -> bytes:
        """Concept: the saved copies a public link serves.
        Contract: returns the artifact's current bytes: a Knowledge entry's body, or the file from file
        storage. It raises ArtifactUnreadable when they cannot be read.
        """

    # [DRIVEN-PORT]: PublicCopies.prepare_images()
    def prepare_images(self) -> PublicImageCopies:
        """Concept: the saved copies a public link serves.
        Contract: returns the reader of the images one copy embeds.
        """

    # [DRIVEN-PORT]: PublicCopies.read_snapshot(key)
    def read_snapshot(self, key: str) -> bytes | None:
        """Concept: the saved copies a public link serves.
        Contract: returns the saved object's bytes; None when it cannot be read, and the failure is logged.
        """

    # [DRIVEN-PORT]: PublicCopies.write_snapshot(link, snapshot)
    def write_snapshot(self, link: PublicLinkIdentity, snapshot: ShareSnapshot) -> SnapshotKeys:
        """Concept: the saved copies a public link serves.
        Contract: saves the snapshot's content and each embedded image under fresh keys in the link's own
        folder, and returns the keys. It is outside the unit of work: a rollback does not remove them.
        """

    # [DRIVEN-PORT]: PublicCopies.delete_objects(keys)
    def delete_objects(self, keys: Iterable[str]) -> None:
        """Concept: the saved copies a public link serves.
        Contract: deletes the saved objects; a failure is logged, not raised.
        Not guaranteed: that every object is gone.
        """


class PublicShareAddress(Protocol):
    # [DRIVEN-PORT]: PublicShareAddress.url(token)
    def url(self, token: str) -> str:
        """Concept: the public addresses of a link.
        Contract: returns the link's public address, on the share host when one is configured, otherwise
        under the front end's share path.
        """

    # [DRIVEN-PORT]: PublicShareAddress.render_url(token, entrypoint)
    def render_url(self, token: str, entrypoint: str | None) -> str | None:
        """Concept: the public addresses of a link.
        Contract: returns the address that renders the shared page; None without a share host or an
        entrypoint.
        """


class PublicShareArchive(Protocol):
    # [DRIVEN-PORT]: PublicShareArchive.entrypoint(data)
    def entrypoint(self, data: bytes) -> str | None:
        """Concept: a web project's bundle.
        Contract: returns the bundle's entry page path; None for an invalid bundle.
        """

    # [DRIVEN-PORT]: PublicShareArchive.asset(data, path)
    def asset(self, data: bytes, path: str) -> tuple[bytes, str] | None:
        """Concept: a web project's bundle.
        Contract: returns the file at the path inside the bundle with its guessed media type; None for an
        invalid bundle or path.
        """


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
    # [DRIVING-PORT]: PublicSharePort.locate(network, kind, key)
    def locate(self, network: str, kind: str, key: str) -> LocatedArtifact:
        """Use case: S4.1, S4.2, S4.3, S4.4.
        Concept: the artifact a public-link request names.
        Contract: returns the active artifact of the kind and id in the network's Workspace. It refuses a
        kind other than file or knowledge (400), and a missing or deleted Workspace or an artifact that is
        missing, not active or in another Workspace (404). It opens no unit of work. Routers and the
        Boundary (app/boundary/public_shares.py) call it.
        """

    # [DRIVING-PORT]: PublicSharePort.read_public_share(located)
    def read_public_share(self, located: LocatedArtifact) -> dict:
        """Use case: S4.3.
        Concept: an artifact's public link as its reader sees it.
        Contract: returns the artifact's current link when it is unrevoked, unexpired and its creator may
        still manage the artifact, otherwise no link, and whether the caller may manage it; the token,
        address and creator only for a signed-in person who may manage it. It refuses a caller who may not
        read the artifact (403). It opens no unit of work.
        """

    # [DRIVING-PORT]: PublicSharePort.publish_public_share(located, expiry)
    def publish_public_share(self, located: LocatedArtifact, expiry: datetime | None) -> dict:
        """Use case: S4.1.
        Concept: a person creating or renewing an artifact's public link.
        Contract: in one unit of work, saves a copy of the artifact as it is now and points the link at it:
        the current usable link keeps its token, an unusable one (expired, or its creator may no longer
        share) is revoked, flushed before the new objects are written, and a new link is made. It checks
        readability, then a signed-in manager, then the expiry. It prepares the copy before it reads the
        current link (for Markdown, the image store too, even with no eligible image). The new pointer is
        exposed only once the objects are saved and the transaction commits; a failed object write or
        commit can leave bytes outside the database, and a deleted, missing or unreadable object never makes
        a token serve other content. A
        Markdown copy embeds up to 20 active images of the same Workspace, each at most 10 MiB, that the
        person may manage. It commits, then deletes the link's previous copies, and returns the link with
        its token and address. When another link for the artifact was created first, it rolls back, deletes
        its own copy and returns that link (500 when there is none). It refuses a caller who may not read
        the artifact, is not a signed-in person or may not manage it (403); an expiry not in the future, a
        live preview or an invalid web project bundle (400); and an unreadable artifact (404). Any error
        rolls back.
        Not guaranteed: that the previous copies are deleted.
        """

    # [DRIVING-PORT]: PublicSharePort.revoke_public_share(located)
    def revoke_public_share(self, located: LocatedArtifact) -> dict:
        """Use case: S4.2.
        Concept: a person ending an artifact's public link.
        Contract: in one unit of work, revokes every unrevoked link of the artifact and commits, without
        writing or deleting an object; returns no link. Readability is checked before management. It refuses a caller who may not read the artifact, is not a signed-in person or may not
        manage it (403). Any error rolls back.
        Not guaranteed: deletion of the saved copies.
        """

    # [DRIVING-PORT]: PublicSharePort.request_public_share(located, request)
    def request_public_share(self, located: LocatedArtifact, request: PublicShareRequest) -> dict:
        """Use case: S4.4.
        Concept: an agent asking a person to approve a public link.
        Contract: in one unit of work, returns the pending request for the same Workspace, room and
        artifact, whatever its agent, reason or expiry, or files a new one: the Approval request with the
        digest of the artifact's primary bytes and the expiry, its approval card in the room, and a
        high-priority notification to the requester and the agent's owner. It checks readability, then an
        active room of the Workspace (neither participation nor readability), then the agent (a signed
        person may name it in the source), then the expiry. It commits; the request and its card commit
        before the notifications when the card is staged, so a notice failure leaves them saved, and a
        refused card means no early commit. It commits before reading the receipt, a reused request too,
        and returns the request's receipt. It refuses a caller who may not read the artifact (403), a missing or deleted room (404),
        a request with no agent (400) and an expiry not in the future (400). Any error rolls back.
        Not guaranteed: one commit for the whole request.
        """

    # [DRIVING-PORT]: PublicSharePort.read_token(token, query)
    def read_token(self, token: str, query: TokenRead) -> dict | PublicBytes | PublicViewer:
        """Use case: S4.5.
        Concept: anyone opening a public link, without signing in.
        Contract: for an unrevoked, unexpired link whose artifact is still active in a Workspace that is
        not deleted and whose creator may still manage it (checked from the token in that order:
        revocation, expiry, Workspace, artifact, the creator's membership and management), returns what the
        query asks for, the content and asset queries from the saved objects: the link's
        metadata and addresses, an embedded image by index, the viewer with its text content for Markdown,
        sheet and text copies, an inline image, video, audio or PDF, a web project's file or an HTML page's
        index.html, or the copy itself. It refuses an expired link (404, with its expiry message), any
        other link (404, unavailable) and a copy that cannot be read (404). It opens no unit of work.
        """


class PublicLinkStaging(Protocol):
    # [DRIVING-PORT]: PublicLinkStaging.stage_revocation(kind, ids)
    def stage_revocation(self, kind: ArtifactKind, ids: Iterable[str]) -> None:
        """Use case: F1.3, K1.2.
        Concept: public links staged in the caller's transaction when their artifacts go away.
        Contract: stages every unrevoked link of the kind and ids as revoked now. The caller owns commit.
        Infrastructure (app/infrastructure/postgres/file_bridges.py) and Business Logic (knowledge writes)
        call it.
        """

    # [DRIVING-PORT]: PublicLinkStaging.stage_file_relocation(old_ids, new_id)
    def stage_file_relocation(self, old_ids: Iterable[str], new_id: str) -> None:
        """Use case: F1.4.
        Concept: public links staged in the caller's transaction when their files are replaced.
        Contract: stages the newest unrevoked link of the old files to point at the new file and revokes
        the others. The caller owns commit. Infrastructure (app/infrastructure/postgres/file_bridges.py)
        calls it.
        """


class PublicShareDecisionStaging(Protocol):
    def stage_public_share_decision(self, workspace: WorkspaceAccessSnapshot, request: PublicArtifactApproval,
                                    actor: DecisionActor) -> None:
        """Stages a person's decision on an agent's public-link request in the caller's transaction:
        an approved request publishes the link with the approval's id, and the decision is posted to the
        request's room. It writes in Approval's session under Approval's lock, and Approval owns commit and
        rollback. An approval checks current membership, artifact existence, management, the stored digest
        and the requested expiry, in that order; a rejection skips those checks. On approval it locks the
        link row, writes the new objects, then flushes the revocation, and saves the link in the approval
        note; a collision reads the winner. Replaced objects stay in storage. It records the id of one
        decision message addressed to the requester; a refused message rolls back the decision and the link
        pointer. No hosted wake runs directly. Only the startup wiring of Approvals' decision staging (app/read_composition.py)
        calls it.
        """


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
