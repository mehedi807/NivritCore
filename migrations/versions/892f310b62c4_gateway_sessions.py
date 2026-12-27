"""Use gateway workspace and session identifiers, retaining internal UUIDs."""

from alembic import op
import sqlalchemy as sa

revision = "892f310b62c4"
down_revision = "64be4f9c0270"


def upgrade() -> None:
    # The previous draft used user identities as the ownership boundary.
    # Never reinterpret those as gateway-managed sharing permissions.
    op.execute("LOCK TABLE workspaces IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM workspaces) THEN
            RAISE EXCEPTION 'Gateway-managed workspaces require a fresh v0.6 database. Preserve the old data.';
          END IF;
        END $$;
    """)
    op.alter_column("workspaces", "user_id", new_column_name="external_id")
    op.execute("ALTER TABLE workspaces RENAME CONSTRAINT workspaces_application_id_user_id_key "
               "TO workspaces_application_id_external_id_key")
    op.rename_table("conversations", "sessions")
    op.drop_column("sessions", "application_id")
    op.add_column("sessions", sa.Column("external_id", sa.String(255), nullable=False))
    op.create_unique_constraint("sessions_workspace_id_external_id_key", "sessions",
                                ["workspace_id", "external_id"])
    op.execute("ALTER INDEX ix_conversations_workspace_id RENAME TO ix_sessions_workspace_id")
    op.alter_column("operations", "conversation_id", new_column_name="session_id")
    op.execute("ALTER INDEX ix_operations_conversation_status RENAME TO ix_operations_session_status")
    op.execute("ALTER TABLE operations RENAME CONSTRAINT operations_conversation_id_fkey "
               "TO operations_session_id_fkey")
    op.execute("ALTER TABLE operations RENAME CONSTRAINT operations_conversation_id_request_key_key "
               "TO operations_session_id_request_key_key")


def downgrade() -> None:
    raise RuntimeError("Restore the previous deployment and its preserved database")
