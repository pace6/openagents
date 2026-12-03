"""Shared order of cards in an issue board column."""
import sqlalchemy as sa
from alembic import op

revision = "e107"
down_revision = "e106"
branch_labels = None
depends_on = None
deployment_backward_compatible = True


def upgrade():
    op.add_column("issues", sa.Column("kanban_position", sa.BigInteger(), nullable=True))


def downgrade():
    op.drop_column("issues", "kanban_position")
