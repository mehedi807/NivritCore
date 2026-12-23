"""Track the live workspace separately from its saved checkpoint."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "6fb2bca18270"
down_revision = "dcd1120e806c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sandboxes", sa.Column("files", postgresql.JSONB(), server_default="{}", nullable=False))
    op.add_column("sandboxes", sa.Column("snapshot_id", sa.Uuid(), nullable=True))
    op.add_column("sandboxes", sa.Column("uploaded_digests", postgresql.JSONB(), server_default="[]", nullable=False))
    op.execute("UPDATE sandboxes SET files = conversations.files FROM conversations WHERE sandboxes.conversation_id = conversations.id")


def downgrade() -> None:
    op.drop_column("sandboxes", "uploaded_digests")
    op.drop_column("sandboxes", "snapshot_id")
    op.drop_column("sandboxes", "files")
