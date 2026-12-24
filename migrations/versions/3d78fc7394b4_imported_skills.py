"""Persist skill imports with workspace snapshots."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "3d78fc7394b4"
down_revision = "6fb2bca18270"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("conversations", "sandboxes"):
        op.add_column(table, sa.Column("imported_skill_ids", postgresql.JSONB(), server_default="[]", nullable=False))


def downgrade() -> None:
    for table in ("sandboxes", "conversations"):
        op.drop_column(table, "imported_skill_ids")
