"""Move knowledge bodies into PostgreSQL and index bot substring searches."""

import logging

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects.postgresql import insert

revision = "e108"
down_revision = "e107"
branch_labels = None
depends_on = None
deployment_backward_compatible = False

logger = logging.getLogger("alembic.runtime.migration")


def _index_valid(name):
    return op.get_bind().scalar(sa.text("""
        SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)
    """), {"name": name})


def _drop_invalid_index(name):
    # A cancelled concurrent build can leave an invalid index that IF NOT EXISTS skips.
    if _index_valid(name) is False:
        op.execute(f"DROP INDEX CONCURRENTLY {name}")


def upgrade():
    if context.is_offline_mode():
        raise RuntimeError("Knowledge migration needs live reads from the old file store")
    from scripts.check_knowledge_nul import scan_legacy_bodies

    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    # The concurrent index builds commit the backfill before Alembic records e108.
    bodies = op.create_table(
        "knowledge_bodies",
        sa.Column("entry_id", sa.Text(), sa.ForeignKey("knowledge_entries.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("legacy_file_missing", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.CheckConstraint("NOT legacy_file_missing OR content = ''", name="ck_knowledge_body_missing_empty"),
        if_not_exists=True,
    )
    put = insert(bodies)
    put = put.on_conflict_do_update(index_elements=[bodies.c.entry_id], set_={
        "content": put.excluded.content,
        "legacy_file_missing": put.excluded.legacy_file_missing,
    })
    bind = op.get_bind()
    entries = bind.execute(sa.text("SELECT id, storage_key FROM knowledge_entries ORDER BY id")).all()

    def save_body(entry_id, content, legacy_file_missing):
        bind.execute(put, {"entry_id": entry_id, "content": content, "legacy_file_missing": legacy_file_missing})

    missing_ids, failures = scan_legacy_bodies(entries, save_body)
    if failures:
        raise RuntimeError("Cannot migrate knowledge bodies: " + "; ".join(failures))
    for entry_id in missing_ids:
        logger.warning("e108: missing legacy knowledge body %s; migrating as empty", entry_id)
    with op.get_context().autocommit_block():
        _drop_invalid_index("idx_events_chat_text_trgm")
        # Match the partial predicate and text expression used by EventStore.
        op.execute("""CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_events_chat_text_trgm ON events
            USING gin ((payload ->> 'content') gin_trgm_ops)
            WHERE type = 'workspace.message.posted' AND coalesce(payload ->> 'message_type', 'chat') = 'chat'
        """)
        _drop_invalid_index("idx_knowledge_body_trgm")
        op.execute("""CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_knowledge_body_trgm ON knowledge_bodies
            USING gin (content gin_trgm_ops)
        """)
        for name in ("idx_events_chat_text_trgm", "idx_knowledge_body_trgm"):
            if _index_valid(name) is not True:
                raise RuntimeError(f"{name} was not valid after its concurrent build")


def downgrade():
    if context.is_offline_mode():
        raise RuntimeError("Knowledge rollback needs live access to the file store")
    from app.storage import get_file_store

    bind = op.get_bind()
    rows = bind.execute(sa.text("""
        SELECT k.id,k.workspace_id,k.slug,b.content
        FROM knowledge_entries k JOIN knowledge_bodies b ON b.entry_id=k.id
        WHERE NOT b.legacy_file_missing
    """))
    for entry_id, workspace_id, slug, content in rows:
        key = get_file_store().save(str(workspace_id), entry_id, f"{slug}.md", content.encode("utf-8"))
        bind.execute(sa.text("UPDATE knowledge_entries SET storage_key=:key WHERE id=:id"), {"key": key, "id": entry_id})
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_events_chat_text_trgm")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_knowledge_body_trgm")
    op.drop_table("knowledge_bodies")
