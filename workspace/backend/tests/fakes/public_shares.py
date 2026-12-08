from dataclasses import replace
from datetime import datetime, timedelta, timezone

from app.business.access import SharedMessageCredential, WorkspaceAccessSnapshot
from app.business.conversations import Message
from app.business.public_shares import (
    FileArtifact, PublicLink, PublicLinkIdentity, PublicShareOperations, SnapshotKeys,
)


class MemoryShares:
    def __init__(self):
        self.workspace_row = WorkspaceAccessSnapshot("workspace", "active", None, True, False, None, ())
        self.artifact_row = FileArtifact("file", "workspace", "active", "reports/report.md", "text/markdown", 6,
                                         "artifact", "private", None, None, None)
        self.knowledge_row = None
        self.images = {}
        self.image_bytes = {}
        self.kind = "human"
        self.email = "owner@example.test"
        self.agent_name = None
        self.readable = True
        self.manager = True
        self.creator_present = True
        self.calls = []
        self.content = b"Report"
        self.existing = self.link("previous", datetime.now(timezone.utc) - timedelta(hours=1))
        self.new_link = None
        self.copy_bytes = {"old": self.content}

    def link(self, token, expiry=None):
        return PublicLink(id=token, token=token, workspace_id="workspace", resource_kind="file", resource_id="file",
                          title="report.md", created_by=f"human:{self.email}", storage_key="old", assets=None,
                          content_type="text/markdown", size=len(self.content), entrypoint=None, revoked_at=None,
                          expires_at=expiry, snapshot_at=None, created_at=None)

    def workspace_by_network(self, network):
        return self.workspace_row if network == "workspace" else None

    def workspace(self, key):
        return self.workspace_by_network(key)

    def file(self, key):
        return self.artifact_row if key == self.artifact_row.id else self.images.get(key)

    def knowledge(self, key):
        return self.knowledge_row if self.knowledge_row and self.knowledge_row.id == key else None

    def caller(self):
        return self

    def member(self, workspace, email):
        assert workspace is self.workspace_row
        return self if self.creator_present and email == self.email else None

    def agent(self, workspace, agent):
        return self

    def may_read(self, located):
        return self.readable

    def may_manage(self, located):
        return self.manager

    def open(self):
        pass

    def write(self):
        pass

    def commit(self):
        self.calls.append("commit")

    def rollback(self):
        self.calls.append("rollback")

    def current(self, kind, key):
        return self.new_link or self.existing

    def by_token(self, token):
        return next((link for link in (self.new_link, self.existing) if link and link.token == token), None)

    def new(self, located):
        return PublicLinkIdentity("next", located.workspace_id, located.kind, located.artifact.id, "next")

    def retire(self, link, stamp):
        self.existing = replace(link, revoked_at=stamp)
        self.calls.append("flush revocation")

    def lock_retiring(self, link):
        assert link is self.existing and link.revoked_at is None
        self.calls.append("lock previous")

    def stage_snapshot(self, link, snapshot, keys, **change):
        assert self.copy_bytes[keys.content] == snapshot.data
        fields = {
            "title": snapshot.title, "content_type": snapshot.content_type, "size": len(snapshot.data),
            "entrypoint": snapshot.entrypoint, "created_by": change["creator"], "expires_at": change["expiry"],
            "created_at": change["stamp"], "snapshot_at": change["stamp"], "storage_key": keys.content,
            "assets": keys.assets,
        }
        if not isinstance(link, PublicLink):
            assert self.existing.revoked_at is not None
            self.new_link = PublicLink(
                id=link.id, token=link.token, workspace_id=link.workspace_id, resource_kind=link.resource_kind,
                resource_id=link.resource_id, revoked_at=None, **fields,
            )
        else:
            self.existing = replace(link, **fields)
        self.calls.append("stage pointer")
        return self.new_link or self.existing

    def refresh(self, link):
        assert self.calls[-1] == "commit"
        return link

    def flush_approval(self):
        self.calls.append("flush approved pointer")

    def revoke(self, kind, keys, when):
        self.existing = replace(self.existing, revoked_at=when)

    def read_artifact(self, located):
        return self.content

    def prepare_images(self):
        self.calls.append("initialize store")
        return self

    def read_image(self, image):
        return self.image_bytes.get(image.id)

    def write_snapshot(self, link, snapshot):
        self.copy_bytes["new"] = snapshot.data
        self.calls.append("write copy")
        assets = []
        for index, image in enumerate(snapshot.images):
            key = f"new-image-{index}"
            self.copy_bytes[key] = image.data
            assets.append({"filename": image.filename, "content_type": image.content_type, "storage_key": key})
        return SnapshotKeys("new", assets or None)

    def read_snapshot(self, key):
        self.calls.append(("read copy", key))
        return self.copy_bytes.get(key)

    def delete_objects(self, keys):
        assert self.calls[-1] == "commit"
        for key in keys:
            self.copy_bytes.pop(key)

    def url(self, token):
        return f"https://example.test/{token}"

    def render_url(self, token, entrypoint):
        return None

    def receipt(self, request):
        return {"id": request.id, "note": request.note}

    def prepare(self, workspace, draft):
        return Message("message", workspace.id, "workspace.message.posted", draft.source, draft.target,
                       1, draft.payload, draft.metadata, draft.visibility)

    def message_credential(self, workspace):
        return SharedMessageCredential()

    async def stage(self, workspace, message, *, approved_agent, allow_refusal):
        assert approved_agent == "bot"
        assert message.metadata["target_agents"] == ["bot"]
        self.calls.append("stage message")
        return True

    def stage_change(self, request, change):
        self.approval = replace(request, **change)

    def operations(self):
        return PublicShareOperations(self, self, self, self, self, self, self, self, self, self)

