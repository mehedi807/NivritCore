"""Persistent user workspaces. Only deploy on a fresh database."""

from alembic import op
import sqlalchemy as sa

revision = "64be4f9c0270"
down_revision = "3d78fc7394b4"


def upgrade() -> None:
    op.execute("""
        LOCK TABLE conversations, workers IN ACCESS EXCLUSIVE MODE;
    """)
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM conversations) OR EXISTS (SELECT FROM workers) THEN
            RAISE EXCEPTION 'v0.6.0 requires a fresh database. Preserve the existing deployment.';
          END IF;
        END $$;
    """)
    op.create_table(
        "workspaces",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("application_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column("host_id", sa.Uuid(), nullable=False, index=True),
        sa.Column("project_id", sa.Integer(), sa.Identity(start=10000), unique=True, nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("application_id", "user_id"),
    )
    op.drop_table("sandboxes")
    for column in ("files", "imported_skill_ids", "storage_dirty", "cleaning_at"):
        op.drop_column("conversations", column)
    op.add_column("conversations", sa.Column(
        "workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    ))
    op.create_index("ix_conversations_workspace_id", "conversations", ["workspace_id"])
    op.add_column("workers", sa.Column("host_id", sa.Uuid(), nullable=False))
    op.create_unique_constraint("workers_host_id_key", "workers", ["host_id"])
    op.add_column("workers", sa.Column("free_bytes", sa.BigInteger(), nullable=False))
    op.drop_constraint("operations_conversation_id_fkey", "operations", type_="foreignkey")
    op.create_foreign_key("operations_conversation_id_fkey", "operations", "conversations",
                          ["conversation_id"], ["id"], ondelete="CASCADE")
    op.add_column("operations", sa.Column("export_until", sa.DateTime(timezone=True)))
    op.create_index("ix_operations_export_until", "operations", ["export_until"])


def downgrade() -> None:
    raise RuntimeError("Use the preserved pre-v0.6 database for rollback")
