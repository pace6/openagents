from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
from types import SimpleNamespace

import pytest

from app.business.access import DecisionActor
from app.business.approvals import PublicArtifactApproval, SpecialApprovalKind
from app.business.sharing import SharingDecisionRefused
from app.business.public_shares import (
    FileArtifact, KnowledgeArtifact, PublicShareRefused, PublicShareRequest,
    ReadPublicAsset, ReadPublicContent, ReadPublicMetadata,
)


from tests.fakes.public_shares import MemoryShares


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


def test_edit_is_invisible_until_public_snapshot_is_refreshed():
    memory = MemoryShares()
    memory.existing = replace(memory.existing, expires_at=None, title="notes.md")
    memory.artifact_row = replace(memory.artifact_row, filename="notes.md")
    memory.copy_bytes["old"] = b"# v1"
    memory.content = b"# v2"
    shares = memory.operations()
    artifact = shares.locate("workspace", "file", "file")

    assert shares.read_token("previous", ReadPublicContent()).content == b"# v1"
    assert shares.publish_public_share(artifact, None)["link"]["token"] == "previous"
    assert shares.read_token("previous", ReadPublicContent()).content == b"# v2"


def test_public_link_management_and_token_are_not_offered_to_an_agent(monkeypatch):
    memory = MemoryShares()
    memory.existing = replace(memory.existing, expires_at=None)
    monkeypatch.setattr(memory, "caller", lambda: SimpleNamespace(
        kind="agent", email=None,
        may_read=lambda artifact: True, may_manage=lambda artifact: False,
    ))
    shares = memory.operations()
    artifact = shares.locate("workspace", "file", "file")

    seen = shares.read_public_share(artifact)
    assert seen["can_manage"] is False and seen["link"]["active"] is True
    assert "token" not in seen["link"] and "url" not in seen["link"]
    with pytest.raises(PublicShareRefused) as refused:
        shares.publish_public_share(artifact, None)
    assert refused.value.status == 403
    with pytest.raises(PublicShareRefused) as refused:
        shares.revoke_public_share(artifact)
    assert refused.value.status == 403


def test_an_owner_can_revoke_and_republish_without_reviving_the_old_token():
    memory = MemoryShares()
    memory.existing = replace(memory.existing, expires_at=None)
    shares = memory.operations()
    artifact = shares.locate("workspace", "file", "file")
    shares.revoke_public_share(artifact)

    for query in (ReadPublicMetadata(), ReadPublicContent()):
        with pytest.raises(PublicShareRefused) as refused:
            shares.read_token("previous", query)
        assert refused.value.status == 404
    fresh = shares.publish_public_share(artifact, None)["link"]["token"]
    assert fresh != "previous"
    with pytest.raises(PublicShareRefused) as refused:
        shares.read_token("previous", ReadPublicMetadata())
    assert refused.value.status == 404
    assert shares.read_token(fresh, ReadPublicMetadata())["title"] == "report.md"


def test_an_expired_snapshot_cannot_be_opened_or_renewed_in_place():
    memory = MemoryShares()
    shares = memory.operations()
    artifact = shares.locate("workspace", "file", "file")
    assert shares.read_public_share(artifact)["link"] is None
    for query in (ReadPublicMetadata(), ReadPublicContent()):
        with pytest.raises(PublicShareRefused, match="expired") as refused:
            shares.read_token("previous", query)
        assert refused.value.status == 404
    fresh = shares.publish_public_share(artifact, None)["link"]["token"]
    assert fresh != "previous"
    with pytest.raises(PublicShareRefused) as refused:
        shares.read_token("previous", ReadPublicMetadata())
    assert refused.value.status == 404
    assert shares.read_token(fresh, ReadPublicMetadata())["title"] == "report.md"


def test_a_new_public_link_accepts_only_a_future_expiry():
    memory = MemoryShares()
    shares = memory.operations()
    artifact = shares.locate("workspace", "file", "file")
    past = datetime.now(timezone.utc) - timedelta(days=1)
    with pytest.raises(PublicShareRefused) as refused:
        shares.publish_public_share(artifact, past)
    assert refused.value.status == 400

    future = datetime.now(timezone.utc) + timedelta(days=7)
    receipt = shares.publish_public_share(artifact, future)["link"]
    assert receipt["expires_at"]
    assert shares.read_token(receipt["token"], ReadPublicMetadata())["expires_at"]


def test_knowledge_snapshot_uses_a_markdown_copy():
    memory = MemoryShares()
    memory.knowledge_row = KnowledgeArtifact("knowledge", "workspace", "active", "Launch plan", "launch-plan",
                                             "private", None, None)
    memory.content = b"| a | b |\n|---|---|\n| 1 | 2 |"
    shares = memory.operations()
    located = shares.locate("workspace", "knowledge", "knowledge")
    token = shares.publish_public_share(located, None)["link"]["token"]
    meta = shares.read_token(token, ReadPublicMetadata())
    assert meta["kind"] == "knowledge" and meta["title"] == "Launch plan"
    assert meta["content_type"] == "text/markdown"
    assert shares.read_token(token, ReadPublicContent()).content.startswith(b"| a | b |")


def _add_public_image(memory, image_id, filename, data):
    memory.images[image_id] = FileArtifact(
        image_id, "workspace", "active", filename, "image/png", len(data), image_id, "private", None, None, None,
    )
    memory.image_bytes[image_id] = data


def test_snapshot_copies_one_image_for_file_links_html_and_bare_ids():
    memory = MemoryShares()
    img = "abc00000-0000-0000-0000-000000000001"
    png = b"\x89PNG\r\n\x1a\n"
    _add_public_image(memory, img, "chart.png", png)
    memory.content = (f'# Report\n\n![chart](/v1/files/{img})\n\n<img src="/workspace/files/{img}">\n\n'
                      f"![bare]({img})\n\n![x](https://example.com/a.png)").encode()
    shares = memory.operations()
    located = shares.locate("workspace", "file", "file")
    token = shares.publish_public_share(located, None)["link"]["token"]
    shared = shares.read_token(token, ReadPublicContent()).content.decode()
    assert "![chart](oa-share-asset:0)" in shared
    assert '<img src="oa-share-asset:0">' in shared
    assert "![bare](oa-share-asset:0)" in shared
    assert "https://example.com/a.png" in shared
    assert f"/v1/files/{img}" not in shared
    assert shares.read_token(token, ReadPublicAsset(0)).content == png
    with pytest.raises(PublicShareRefused) as refused:
        shares.read_token(token, ReadPublicAsset(1))
    assert refused.value.status == 404


def test_snapshot_keeps_unmanaged_images_and_code_unchanged(monkeypatch):
    memory = MemoryShares()
    theirs, mine = "abc00000-0000-0000-0000-000000000001", "abc00000-0000-0000-0000-000000000002"
    png = b"\x89PNG\r\n\x1a\nfake"
    _add_public_image(memory, theirs, "admins.png", png)
    _add_public_image(memory, mine, "mine.png", png)
    monkeypatch.setattr(memory, "may_manage", lambda artifact: artifact.artifact.id != theirs)
    memory.content = (f"![a](/v1/files/{theirs})\n![b](/v1/files/{mine})\n\n"
                      f"```\n![c](/v1/files/{mine})\n```\n`![d](/v1/files/{mine})`").encode()
    shares = memory.operations()
    located = shares.locate("workspace", "file", "file")
    token = shares.publish_public_share(located, None)["link"]["token"]
    content = shares.read_token(token, ReadPublicContent()).content.decode()
    assert f"![a](/v1/files/{theirs})" in content
    assert "![b](oa-share-asset:0)" in content
    assert f"![c](/v1/files/{mine})" in content and f"`![d](/v1/files/{mine})`" in content
    with pytest.raises(PublicShareRefused) as refused:
        shares.read_token(token, ReadPublicAsset(1))
    assert refused.value.status == 404


def test_public_request_refuses_an_agent_that_cannot_read_the_artifact():
    memory = MemoryShares()
    memory.kind, memory.agent_name, memory.readable = "agent", "agent-alpha", False
    shares = memory.operations()
    artifact = shares.locate("workspace", "file", "file")
    with pytest.raises(PublicShareRefused, match="No access to this artifact") as refused:
        shares.request_public_share(artifact, PublicShareRequest("general", "agent-alpha", None, None, None))
    assert refused.value.status == 403


def _approval_with_source(data, *, status="approved"):
    return PublicArtifactApproval(
        id="approval", workspace_id="workspace", status=status, channel_name="general", requested_by="bot",
        kind=SpecialApprovalKind.PUBLIC_SHARE, action="Create a public link", details=None, risk="medium",
        required_role="any", assignee_email=None, policy_requirements={"share_artifact_kind": "file",
            "share_artifact_id": "file", "share_digest": hashlib.sha256(data).hexdigest()},
        note=None, resolved_by="owner@example.test", resolved_by_role="member", resolution_event_id=None,
        request_event_id="request", created_at=None, resolved_at=None, expires_at=None,
    )


def test_publication_cannot_be_approved_by_an_artifact_reader():
    memory = MemoryShares()
    memory.content = b"# done"
    memory.manager = False
    shares = memory.operations()
    actor = DecisionActor(memory.email, "Max", "member")
    with pytest.raises(SharingDecisionRefused) as refused:
        shares.stage_public_share_decision(memory.workspace_row, _approval_with_source(b"# done"), actor)
    assert refused.value.status == 403
    assert "owner or an admin" in str(refused.value)
    assert memory.new_link is None


def test_publication_rejection_emits_the_decision_without_a_link():
    memory = MemoryShares()
    shares = memory.operations()
    shares.stage_public_share_decision(memory.workspace_row, _approval_with_source(memory.content, status="rejected"),
                                       DecisionActor(memory.email, "Owner", "member"))
    assert memory.new_link is None
    assert shares.read_public_share(shares.locate("workspace", "file", "file"))["link"] is None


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
