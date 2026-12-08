from dataclasses import replace
from hashlib import sha256
from datetime import datetime, timedelta, timezone

import pytest

from app.business.access import DecisionActor, SharedMessageCredential, WorkspaceAccessSnapshot
from app.business.approvals import PublicArtifactApproval, SpecialApprovalKind
from app.business.conversations import Message
from app.business.public_shares import (
    FileArtifact, PublicLink, PublicLinkIdentity, PublicShareOperations, PublicShareRefused, ReadPublicAsset,
    ReadPublicContent, ReadPublicMetadata, SnapshotKeys,
)

from app.business.sharing import SharingDecisionRefused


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
        self.staged_approval = None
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

    def revoke(self, kind, keys, when):
        if self.existing.resource_kind == kind and self.existing.resource_id in keys:
            self.retire(self.existing, when)

    def lock_retiring(self, link):
        assert link is self.existing and link.revoked_at is None
        self.calls.append("lock previous")

    def stage_snapshot(self, link, snapshot, keys, **change):
        assert self.copy_bytes[keys.content] == snapshot.data
        assert snapshot.title == "report.md"
        assert snapshot.content_type == "text/markdown"
        self.staged_approval = change.get('approval')
        if not isinstance(link, PublicLink):
            assert self.existing is None or self.existing.revoked_at is not None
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
        return PublicShareOperations(self, self, self, self, self, self, self, self, self, self)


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

@pytest.mark.parametrize(("network", "kind", "key", "status", "detail"), [
    ("absent", "other", "file", 400, "kind must be file or knowledge"),
    ("absent", "file", "file", 404, "Not found"),
    ("workspace", "file", "absent", 404, "Not found"),
], ids=["kind-first", "absent-workspace", "absent-artifact"])
def test_locate_refuses_invalid_location_before_any_actor_lookup(network, kind, key, status, detail):
    shares = MemoryShares().operations()
    with pytest.raises(PublicShareRefused, match=detail) as refused:
        shares.locate(network, kind, key)
    assert refused.value.status == status


def test_an_active_link_receipt_reveals_the_token_only_to_its_manager(monkeypatch):
    memory = MemoryShares()
    memory.existing = replace(memory.existing, expires_at=None)
    shares = memory.operations()
    located = shares.locate("workspace", "file", "file")
    assert shares.read_public_share(located)["link"]["token"] == "previous"
    creator = MemoryShares()
    monkeypatch.setattr(memory, "member", lambda _workspace, _email: creator)
    memory.manager = False
    visible = shares.read_public_share(located)

    assert visible["can_manage"] is False and visible["link"]["active"] is True
    assert set(visible["link"]) == {"active", "created_at", "snapshot_at", "expires_at"}


@pytest.mark.parametrize(("action", "actor", "detail"), [
    ("publish_public_share", "machine", "Only a signed-in person can create a public link"),
    ("publish_public_share", "human", "Only the artifact's owner or an admin can create a public link"),
    ("revoke_public_share", "machine", "Only the artifact's owner or an admin can revoke a public link"),
    ("revoke_public_share", "human", "Only the artifact's owner or an admin can revoke a public link"),
], ids=["publish-machine", "publish-reader", "revoke-machine", "revoke-reader"])
def test_public_link_management_refuses_a_machine_or_read_only_person(action, actor, detail):
    memory = MemoryShares()
    memory.kind = actor
    memory.manager = actor == "machine"
    shares = memory.operations()
    located = shares.locate("workspace", "file", "file")
    args = (None,) if action == "publish_public_share" else ()

    with pytest.raises(PublicShareRefused, match=detail) as refused:
        getattr(shares, action)(located, *args)
    assert refused.value.status == 403


@pytest.mark.parametrize("action", ["read_public_share", "publish_public_share", "revoke_public_share"])
def test_every_link_operation_refuses_an_administrator_without_read_access(action):
    memory = MemoryShares()
    memory.readable = False
    memory.existing = replace(memory.existing, expires_at=None)
    shares = memory.operations()
    located = shares.locate("workspace", "file", "file")
    args = (None,) if action == "publish_public_share" else ()

    with pytest.raises(PublicShareRefused, match="No access to this artifact") as refused:
        getattr(shares, action)(located, *args)
    assert refused.value.status == 403

    memory.readable = True
    assert shares.read_public_share(located)["link"]["token"] == "previous"

@pytest.mark.parametrize("replace_expired", [False, True], ids=["new", "replace-expired"])
def test_approved_publication_stores_bytes_before_staging_links_and_flushing_approval(replace_expired):
    memory = MemoryShares()
    if not replace_expired:
        memory.existing = None
    shares = memory.operations()
    request = publication_approval(memory)

    shares.stage_public_share_decision(memory.workspace_row, request, DecisionActor(memory.email, "Owner", "member"))

    assert memory.calls.index("write copy") < min(memory.calls.index("stage pointer"), memory.calls.index("flush approved pointer"))
    assert ("flush revocation" in memory.calls) is replace_expired
    if replace_expired:
        assert memory.calls.index("write copy") < memory.calls.index("flush revocation")
    assert memory.staged_approval == request.id


def publication_approval(memory, **policy):
    return PublicArtifactApproval(
        id="approval", workspace_id="workspace", status="approved", channel_name="general", requested_by="bot",
        kind=SpecialApprovalKind.PUBLIC_SHARE, action="Create a public link", details=None, risk="medium",
        required_role="any", assignee_email=None,
        policy_requirements={"share_artifact_kind": "file", "share_artifact_id": "file"} | policy,
        note=None, resolved_by=memory.email, resolved_by_role="member", resolution_event_id=None,
        request_event_id="request", created_at=None, resolved_at=None, expires_at=None,
    )


def test_changed_artifact_refuses_approval_before_copying_bytes():
    memory = MemoryShares()
    request = publication_approval(memory, share_digest=sha256(memory.content).hexdigest())
    memory.content = b"changed report"

    with pytest.raises(SharingDecisionRefused) as refused:
        memory.operations().stage_public_share_decision(
            memory.workspace_row, request, DecisionActor(memory.email, "Owner", "member"),
        )

    assert refused.value.status == 409
    assert str(refused.value) == "The artifact changed after the agent asked. Reject this request and ask the agent again."
    assert "write copy" not in memory.calls
    assert memory.new_link is None


def test_failed_publication_copy_stages_no_link(monkeypatch):
    memory = MemoryShares()
    memory.existing = None
    request = publication_approval(memory)
    writes = []

    def write_snapshot(link, snapshot):
        writes.append((link.resource_id, snapshot.data))
        raise OSError("object store failure")

    monkeypatch.setattr(memory, "write_snapshot", write_snapshot)
    with pytest.raises(OSError, match="object store failure"):
        memory.operations().stage_public_share_decision(
            memory.workspace_row, request, DecisionActor(memory.email, "Owner", "member"),
        )

    assert writes == [("file", b"Report")]
    assert memory.new_link is None
    assert "stage pointer" not in memory.calls
