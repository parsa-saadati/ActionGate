"""Index immutable cursor columns and reserve space for in-page updates."""

from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade():
    op.create_index(
        "ix_action_requests_environment_id_created_at_id",
        "action_requests",
        ["environment_id", "created_at", "id"],
    )
    op.drop_index("ix_action_requests_environment_id_status_created_at", table_name="action_requests")
    op.execute("ALTER TABLE action_requests SET (fillfactor=62)")


def downgrade():
    op.create_index(
        "ix_action_requests_environment_id_status_created_at",
        "action_requests",
        ["environment_id", "status", "created_at"],
    )
    op.drop_index("ix_action_requests_environment_id_created_at_id", table_name="action_requests")
    op.execute("ALTER TABLE action_requests RESET (fillfactor)")
