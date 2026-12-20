"""Bot notices: the kinds of message a paired bot sends when something happens, and where the team wants each.

A bot declares its notices (PUT /v1/bot/notices); each goes to the direct message of whoever connected the bot
until the team picks a room or another person's chat, or leaves it. The latest 20 messages of each are kept for
the team's view. Two new tables, so the version before this one runs unchanged.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "e112"
down_revision = "e111"
branch_labels = None
depends_on = None
deployment_backward_compatible = True


def upgrade():
    op.create_table(
        "bot_notices",
        sa.Column("workspace_id", UUID(as_uuid=False), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_name", sa.Text(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("what", sa.Text(), nullable=False, server_default=""),
        sa.Column("loud", sa.Boolean(), nullable=False, server_default=sa.text("FALSE")),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("taken", sa.Boolean(), nullable=False, server_default=sa.text("TRUE")),
        sa.Column("room", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("declared_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "agent_name", "key"),
    )
    op.create_table(
        "bot_notice_sent",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("workspace_id", UUID(as_uuid=False), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_name", sa.Text(), nullable=False),
        sa.Column("notice_key", sa.Text(), nullable=False),
        sa.Column("ref", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False, server_default=""),
        sa.Column("message_id", sa.Text(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False),
        sa.UniqueConstraint("workspace_id", "agent_name", "ref", name="uq_bot_notice_sent_ref"),
    )
    op.create_index("idx_bot_notice_sent_notice", "bot_notice_sent",
                    ["workspace_id", "agent_name", "notice_key", "sent_at"])


def downgrade():
    op.drop_index("idx_bot_notice_sent_notice", table_name="bot_notice_sent")
    op.drop_table("bot_notice_sent")
    op.drop_table("bot_notices")
