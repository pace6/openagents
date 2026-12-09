"""Knowledge read adapter queries on SQLite."""

from datetime import datetime, timedelta, timezone

from app.business.files import AgentReader, PersonReader
from app.business.knowledge import ReadRight
from app.infrastructure.postgres.conversations import open_read_scope
from app.infrastructure.postgres.knowledge import PostgresKnowledgeAccess, PostgresKnowledgeEntries
from app.models import (
    Channel, ChannelAgentSharing, ChannelHumanMember, ChannelMember, KnowledgeFolder,
    ResourceGrant,
)
from tests.characterization_helpers import sign_in  # noqa: F401
from tests.knowledge_characterization_helpers import seed_bot, seed_entry, seed_workspace


def test_active_slug_is_exact_and_workspace_scoped(db):
    """KnowledgeEntries.active_slug matches the exact slug in its Workspace."""
    home = seed_workspace(db, "knowledge-slug-scope")
    other = seed_workspace(db, "knowledge-other-slug")
    seed_entry(db, home, "local", slug="shared-name", body="local body", visibility="public")
    seed_entry(db, other, "foreign", slug="shared-name", body="foreign body", visibility="public")
    db.commit()
    with open_read_scope(db, home["id"]):
        store = PostgresKnowledgeEntries()
        assert store.active_slug("SHARED-NAME") is None
        assert store.active_slug("shared-name").id == "local"


def test_blank_listing_returns_oldest_last_across_both_statuses(db):
    """KnowledgeEntries.listing orders the unfiltered result by updated time descending."""
    workspace = seed_workspace(db, "knowledge-list-scope")
    now = datetime.now(timezone.utc)
    for n, key in enumerate(("last-public", "first-public", "hidden", "trashed")):
        seed_entry(db, workspace, key, status="deleted" if key == "trashed" else "active",
                   updated_at=now + timedelta(seconds=n))
    db.commit()
    with open_read_scope(db, workspace["id"]):
        assert [row.id for row in PostgresKnowledgeEntries().listing("", offset=0, limit=100)] == [
            "trashed", "hidden", "first-public", "last-public",
        ]


def test_list_count_with_active_status_leaves_out_trashed_entries(db):
    """KnowledgeEntries.count only counts the requested status for the Workspace."""
    workspace = seed_workspace(db, "knowledge-list-scope")
    for key in ("last-public", "first-public", "hidden", "trashed"):
        seed_entry(db, workspace, key, status="deleted" if key == "trashed" else "active")
    db.commit()
    with open_read_scope(db, workspace["id"]):
        assert PostgresKnowledgeEntries().count("active") == 3


def test_folders_are_returned_in_path_order(db):
    """KnowledgeEntries.folders lists the workspace folders in path order."""
    home = seed_workspace(db, "knowledge-folders")
    db.add_all([KnowledgeFolder(workspace_id=home["id"], path="Engineering/Plans"),
                KnowledgeFolder(workspace_id=home["id"], path="Engineering")])
    db.commit()
    with open_read_scope(db, home["id"]):
        assert PostgresKnowledgeEntries().folders() == ["Engineering", "Engineering/Plans"]


def test_metadata_wildcards_sort_first_and_body_wildcards_are_literal(db):
    """KnowledgeEntries.candidates ranks metadata before body and escapes body wildcards."""
    workspace = seed_workspace(db, "knowledge-search-order")
    now = datetime.now(timezone.utc)
    seed_entry(db, workspace, "metadata", visibility="public", title="100 percent ready", updated_at=now)
    seed_entry(db, workspace, "body", visibility="public", title="Literal entry", body="We are 100% ready to ship.",
               updated_at=now + timedelta(seconds=1))
    seed_entry(db, workspace, "wildcard-body", visibility="public", title="Body decoy",
               body="We are 100 percent ready to ship.", updated_at=now + timedelta(seconds=2))
    seed_entry(db, workspace, "private", visibility="private", owner="human:other@issue.test", title="100% ready later",
               updated_at=now + timedelta(seconds=3))
    db.commit()
    with open_read_scope(db, workspace["id"]):
        assert [(hit.entry.id, hit.matched_metadata) for hit in PostgresKnowledgeEntries().candidates("100% ready")] == [
            ("private", True), ("metadata", True), ("body", False),
        ]


def test_search_finds_thai_body_text(db):
    """KnowledgeEntries.candidates matches explicit Thai text in Markdown."""
    workspace = seed_workspace(db, "knowledge-thai-search")
    seed_entry(db, workspace, "entry-thai", body="สวัสดีครับ ทดสอบการค้นหา ภาษาไทย", visibility="public")
    seed_entry(db, workspace, "different", body="บันทึกทั่วไปและข่าวประจำวัน", visibility="public")
    db.commit()
    with open_read_scope(db, workspace["id"]):
        assert [hit.entry.id for hit in PostgresKnowledgeEntries().candidates("ทดสอบการค้นหา")] == ["entry-thai"]


def test_bulk_projection_includes_matching_thread_shared_agent_key(db, sign_in):
    """KnowledgeAccess.visible_ids retains the legacy match between a private entry ID and a thread-shared agent."""
    workspace = seed_workspace(db, "knowledge-thread-share")
    sign_in(workspace, "writer")
    sign_in(workspace, "reader")
    cfg = seed_bot(db, workspace)
    channel = Channel(workspace_id=workspace["id"], name="shared-room", status="active", visibility="public")
    db.add(channel)
    db.flush()
    db.add_all([
        ChannelAgentSharing(channel_id=channel.id, owner_email="writer@issue.test", enabled=True),
        ChannelHumanMember(channel_id=channel.id, user_email="writer@issue.test"),
        ChannelHumanMember(channel_id=channel.id, user_email="reader@issue.test"),
        ChannelMember(channel_id=channel.id, agent_name=cfg.agent_name),
    ])
    seed_entry(db, workspace, cfg.agent_name, visibility="private", owner="human:writer@issue.test")
    seed_entry(db, workspace, "other-private", visibility="private", owner="human:writer@issue.test")
    db.commit()
    with open_read_scope(db, workspace["id"]):
        access = PostgresKnowledgeAccess()
        reader = access.hold(PersonReader("reader@issue.test", "member"))
        assert access.visible_ids(reader, PostgresKnowledgeEntries().listing("active")) == {cfg.agent_name}


def test_point_facts_distinguish_direct_and_owner_inherited_access(db, sign_in):
    """KnowledgeAccess.point explains direct and owner-inherited access separately."""
    workspace = seed_workspace(db, "knowledge-shared-bot")
    sign_in(workspace, "writer")
    cfg = seed_bot(db, workspace)
    seed_entry(db, workspace, "inherited", visibility="private", owner="human:writer@issue.test")
    seed_entry(db, workspace, "direct", visibility="private", owner="human:someone-else@issue.test")
    db.add(ResourceGrant(workspace_id=workspace["id"], resource_kind="knowledge", resource_id="direct",
                         grantee_kind="agent", grantee_id=cfg.agent_name, rights=["read"]))
    db.commit()
    with open_read_scope(db, workspace["id"]):
        access = PostgresKnowledgeAccess()
        reader = access.hold(AgentReader(cfg.agent_name, "writer@issue.test"))
        entries = PostgresKnowledgeEntries()
        assert access.point(reader, entries.active_id("inherited")) is ReadRight.INHERITED_FROM_OWNER
        assert access.point(reader, entries.active_id("direct")) is ReadRight.ALLOWED
