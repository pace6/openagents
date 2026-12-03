"""Version derived file content after in-place edits."""
import sqlalchemy as sa
from alembic import op

revision = "e108"
down_revision = "e107"
branch_labels = None
depends_on = None
deployment_backward_compatible = True


def upgrade():
    op.add_column("files", sa.Column("content_sha256", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("files", "content_sha256")
