"""Bot runs still being followed, so a restart can pick them up (Pixel Team #43)."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = 'e105'
down_revision = 'e104'
branch_labels = None
depends_on = None
# A new table only: the version before ignores it.
deployment_backward_compatible = True


def upgrade():
    op.create_table(
        'pending_bot_runs',
        sa.Column('id', sa.Text(), primary_key=True),
        sa.Column('workspace_id', UUID(as_uuid=False), sa.ForeignKey('workspaces.id', ondelete='CASCADE'),
                  nullable=False),
        sa.Column('agent_name', sa.Text(), nullable=False),
        sa.Column('run_id', sa.Text(), nullable=False),
        sa.Column('trigger', JSONB(), nullable=False),
        sa.Column('depth', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('holder', sa.Text(), nullable=False),
        sa.Column('heartbeat_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('NOW()'), nullable=False),
    )
    op.create_index('ix_pending_bot_runs_heartbeat_at', 'pending_bot_runs', ['heartbeat_at'])


def downgrade():
    op.drop_index('ix_pending_bot_runs_heartbeat_at', table_name='pending_bot_runs')
    op.drop_table('pending_bot_runs')
