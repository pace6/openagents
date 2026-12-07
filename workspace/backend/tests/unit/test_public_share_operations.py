from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.business.access import DecisionActor, SharedMessageCredential
from app.business.conversations import Message
from app.business.public_shares import (
    PublicShareOperations, PublicShareRefused, ReadPublicAsset, ReadPublicContent, ReadPublicMetadata, SnapshotKeys,
)


class MemoryShares:
    def __init__(self):
        self.workspace_row = SimpleNamespace(id="workspace", status="active")
        self.artifact_row = SimpleNamespace(id="file", workspace_id="workspace", status="active",
                                            filename="reports/report.md", content_type="text/markdown")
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
        self.existing.storage_key = "old"

    def link(self, token, expiry=None):
        return SimpleNamespace(id=token, token=token, workspace_id="workspace", resource_kind="file", resource_id="file",
                               title="report.md", created_by=f"human:{self.email}", storage_key=None, assets=None,
                               content_type="text/markdown", size=len(self.content), entrypoint=None, revoked_at=None,
                               expires_at=expiry, snapshot_at=None, created_at=None)

    def workspace_by_network(self, network):
        return self.workspace_row if network == "workspace" else None

    def workspace(self, key):
        return self.workspace_by_network(key)

    def artifact(self, key, kind):
        return self.artifact_row if (kind, key) == ("file", "file") else None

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
        self.new_link = self.link("next")
        return self.new_link

    def retire(self, link, stamp):
        link.revoked_at = stamp
        self.calls.append("flush revocation")

    def lock_retiring(self, link):
        assert link is self.existing and link.revoked_at is None
        self.calls.append("lock previous")

    def stage_snapshot(self, link, snapshot, keys, **change):
        assert self.copy_bytes[keys.content] == snapshot.data
        assert snapshot.title == "report.md"
        assert snapshot.content_type == "text/markdown"
        if change["fresh"]:
            assert self.existing.revoked_at is not None
        link.storage_key = keys.content
        self.calls.append("stage pointer")

    def refresh(self, link):
        assert self.calls[-1] == "commit"

    def flush_approval(self):
        self.calls.append("flush approved pointer")

    def read_artifact(self, located):
        return self.content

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

    def save_receipt(self, request, event, *, decision):
        assert decision
        request.resolution_event_id = event

    def operations(self):
        return PublicShareOperations(self, self, self, self, self, self, self, self, self, self)


@pytest.mark.parametrize("approved", [False, True], ids=["direct", "approval"])
def test_publication_keeps_the_two_orders_around_object_storage(approved):
    memory = MemoryShares()
    shares = memory.operations()

    if approved:
        request = SimpleNamespace(id="approval", status="approved", channel_name="general", requested_by="bot",
                                  action="Create a public link", note=None, policy_requirements={
                                      "share_artifact_kind": "file", "share_artifact_id": "file",
                                  })
        shares.stage_public_share_decision(memory.workspace_row, request, DecisionActor(memory.email, "Owner", "member"))
        assert request.note == "Public link: https://example.test/next"
        assert request.resolution_event_id == "message"
        assert memory.calls == ["lock previous", "write copy", "flush revocation", "stage pointer",
                                "flush approved pointer", "stage message"]
    else:
        artifact = shares.locate("workspace", "file", "file")
        reply = shares.publish_public_share(artifact, None)
        assert reply["link"]["token"] == "next"
        assert memory.calls == ["flush revocation", "write copy", "stage pointer", "commit"]
    assert memory.existing.revoked_at is not None
    assert memory.copy_bytes["old"] == memory.content


def test_token_reads_check_creator_rights_before_snapshot_or_asset_bytes():
    memory = MemoryShares()
    memory.existing.expires_at = None
    memory.existing.assets = [{"filename": "logo.png", "storage_key": "asset", "content_type": "image/png"}]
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
    memory.existing.expires_at = None
    memory.existing.assets = [{"storage_key": "old-image"}]
    memory.copy_bytes.update({"old-image": b"old image", "other": b"unrelated"})
    shares = memory.operations()
    artifact = shares.locate("workspace", "file", "file")

    assert shares.publish_public_share(artifact, None)["link"]["token"] == "previous"
    assert memory.calls == ["write copy", "stage pointer", "commit"]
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
