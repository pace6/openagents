"""When each person last used a workspace, for who is online (Pixel Team)."""
import sqlalchemy as sa
from alembic import op

revision = 'e106'
down_revision = 'e105'
branch_labels = None
depends_on = None
# A new nullable column only: the version before ignores it.
deployment_backward_compatible = True


def upgrade():
    op.add_column('workspace_memberships', sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column('workspace_memberships', 'last_seen_at')
