"""Bot sources: a place a team brings bots from (Erawan, first), connected once with a code.

The Workspace asks a source for its bots and hands it a pairing code for each one the team ticks; the
bot then pairs as any bot does (bot_links). A pairing code may now be made for a source
(bot_pairing_codes.purpose = "source"). A new table and a nullable column, so the version before
this one runs unchanged.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "e111"
down_revision = "e110"
branch_labels = None
depends_on = None
deployment_backward_compatible = True


def upgrade():
    op.add_column("bot_pairing_codes", sa.Column("purpose", sa.Text(), nullable=True))
    op.create_table(
        "bot_sources",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("workspace_id", UUID(as_uuid=False), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("root_url", sa.Text(), nullable=False),
        sa.Column("api_key", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_bot_sources_workspace", "bot_sources", ["workspace_id"])


def downgrade():
    op.drop_index("ix_bot_sources_workspace", table_name="bot_sources")
    op.drop_table("bot_sources")
    op.drop_column("bot_pairing_codes", "purpose")
