"""Uploaded pictures (rooms, people, bots) and a bot's own picture (Pixel Team #31)."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = 'e104'
down_revision = 'u103'
branch_labels = None
depends_on = None
# Adds a table and a nullable column: the version before ignores both.
deployment_backward_compatible = True


def upgrade():
    op.create_table(
        'pictures',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('workspace_id', UUID(as_uuid=False), sa.ForeignKey('workspaces.id', ondelete='CASCADE'),
                  nullable=False, index=True),
        sa.Column('storage_key', sa.Text(), nullable=False),
        sa.Column('created_by', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('NOW()'), nullable=False),
    )
    op.add_column('workspace_members', sa.Column('avatar', sa.Text(), nullable=True))


def downgrade():
    op.drop_column('workspace_members', 'avatar')
    op.drop_table('pictures')
