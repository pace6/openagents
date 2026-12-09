from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.business.access import DecisionActor, SharedMessageCredential, WorkspaceAccessSnapshot
from app.business.approvals import PublicArtifactApproval, SpecialApprovalKind
from app.business.conversations import Message
from app.business.public_shares import (
    LIVE_PREVIEW_TYPE, FileArtifact, PublicLink, PublicLinkIdentity, PublicShareOperations, PublicShareRefused, ReadPublicAsset,
    ReadPublicContent, ReadPublicMetadata, SnapshotKeys,
)
from tests.unit.shared_facts import MemoryRooms


class MemoryShares:
    def __init__(self):
        self.workspace_row = WorkspaceAccessSnapshot("workspace", "active", None, True, False, None, ())
        self.artifact_row = FileArtifact("file", "workspace", "active", "reports/report.md", "text/markdown", 6,
                                         "artifact", "private", None, None, None)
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
        return self.artifact_row if key == "file" else None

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
        return self.existing if self.existing.token == token else None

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
        assert snapshot.title == "report.md"
        assert snapshot.content_type == self.artifact_row.content_type
        if not isinstance(link, PublicLink):
            assert self.existing.revoked_at is not None
            self.new_link = replace(self.link(link.token), storage_key=keys.content)
        else:
            self.existing = replace(link, storage_key=keys.content)
        self.calls.append("stage pointer")
        return self.new_link or self.existing

    def refresh(self, link):
        assert self.calls[-1] == "commit"
        return link

    def flush_approval(self):
        self.calls.append("flush approved pointer")

    def read_artifact(self, located):
        return self.content

    def entrypoint(self, data):
        return None

    def prepare_images(self):
        self.calls.append("initialize store")
        return self

    def write_snapshot(self, link, snapshot):
        self.copy_bytes["new"] = snapshot.data
        self.calls.append("write copy")
        return SnapshotKeys("new", None)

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
        return PublicShareOperations(self, self, self, self, self, self, self, self, self, self, MemoryRooms())


@pytest.mark.parametrize("approved", [False, True], ids=["direct", "approval"])
def test_publication_keeps_the_two_orders_around_object_storage(approved):
    memory = MemoryShares()
    shares = memory.operations()

    if approved:
        request = PublicArtifactApproval(
            id="approval", workspace_id="workspace", status="approved", channel_name="general", requested_by="bot",
            kind=SpecialApprovalKind.PUBLIC_SHARE, action="Create a public link", details=None, risk="medium",
            required_role="any", assignee_email=None, policy_requirements={"share_artifact_kind": "file",
                                                                         "share_artifact_id": "file"},
            note=None, resolved_by=memory.email, resolved_by_role="member", resolution_event_id=None,
            request_event_id="request", created_at=None, resolved_at=None, expires_at=None,
        )
        shares.stage_public_share_decision(memory.workspace_row, request, DecisionActor(memory.email, "Owner", "member"))
        assert memory.approval.note == "Public link: https://example.test/next"
        assert memory.approval.resolution_event_id == "message"
        assert memory.calls == ["initialize store", "lock previous", "write copy", "flush revocation", "stage pointer",
                                "flush approved pointer", "stage message"]
    else:
        artifact = shares.locate("workspace", "file", "file")
        reply = shares.publish_public_share(artifact, None)
        assert reply["link"]["token"] == "next"
        assert memory.calls == ["initialize store", "flush revocation", "write copy", "stage pointer", "commit"]
    assert memory.existing.revoked_at is not None
    assert memory.copy_bytes["old"] == memory.content


def test_token_reads_check_creator_rights_before_snapshot_or_asset_bytes():
    memory = MemoryShares()
    memory.existing = replace(memory.existing, expires_at=None, assets=[{
        "filename": "logo.png", "storage_key": "asset", "content_type": "image/png",
    }])
    memory.copy_bytes["asset"] = b"image"
    shares = memory.operations()
    assert shares.read_token("previous", ReadPublicContent()).content == memory.content
    assert shares.read_token("previous", ReadPublicAsset(0)).content == b"image"
    assert shares.read_token("previous", ReadPublicMetadata())["title"] == "report.md"

    memory.calls.clear()
    memory.manager = False
    for query in (ReadPublicMetadata(), ReadPublicContent(), ReadPublicAsset(0)):
        with pytest.raises(PublicShareRefused, match="This link is no longer available"):
            shares.read_token("previous", query)
    assert memory.calls == []


def test_direct_refresh_keeps_the_token_and_cleans_only_the_replaced_copy_after_commit():
    memory = MemoryShares()
    memory.existing = replace(memory.existing, expires_at=None, assets=[{"storage_key": "old-image"}])
    memory.copy_bytes.update({"old-image": b"old image", "other": b"unrelated"})
    shares = memory.operations()
    artifact = shares.locate("workspace", "file", "file")

    assert shares.publish_public_share(artifact, None)["link"]["token"] == "previous"
    assert memory.calls == ["initialize store", "write copy", "stage pointer", "commit"]
    assert memory.copy_bytes == {"new": memory.content, "other": b"unrelated"}


def test_artifact_read_permission_precedes_publication_management_and_expiry():
    memory = MemoryShares()
    shares = memory.operations()
    artifact = shares.locate("workspace", "file", "file")
    memory.readable = False
    memory.kind = "machine"
    with pytest.raises(PublicShareRefused, match="No access to this artifact") as error:
        shares.publish_public_share(artifact, memory.existing.expires_at)
    assert error.value.status == 403
    assert memory.calls == ["rollback"]


def test_live_preview_cannot_be_published_as_a_public_link():
    memory = MemoryShares()
    memory.artifact_row = replace(memory.artifact_row, content_type=LIVE_PREVIEW_TYPE)
    shares = memory.operations()
    artifact = shares.locate("workspace", "file", "file")

    with pytest.raises(PublicShareRefused, match="web project") as refusal:
        shares.publish_public_share(artifact, None)

    assert refusal.value.status == 400


def test_a_project_with_an_invalid_archive_cannot_be_published_as_a_public_link():
    memory = MemoryShares()
    memory.artifact_row = replace(memory.artifact_row, content_type="application/vnd.openagents.web-project+zip")
    shares = memory.operations()
    artifact = shares.locate("workspace", "file", "file")
    with pytest.raises(PublicShareRefused, match="This web project's bundle is invalid") as refusal:
        shares.publish_public_share(artifact, None)
    assert refusal.value.status == 400
