"""Bound queue scans by indexing unfinished dispatches and unsent events."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.create_index(
        "ix_dispatch_pending",
        "dispatch",
        ["not_before", "id"],
        postgresql_where=sa.text("status IN ('ready','claimed')"),
    )
    op.drop_index("ix_dispatch_ready", table_name="dispatch")
    op.add_column("event_outbox", sa.Column("occurred_at", sa.DateTime(timezone=True)))
    op.execute("""
        UPDATE event_outbox o SET occurred_at=a.occurred_at
        FROM audit_events a WHERE a.id=o.event_id
    """)
    op.alter_column("event_outbox", "occurred_at", nullable=False)
    op.create_index("ix_outbox_order", "event_outbox", ["occurred_at", "event_id"])
    op.execute("""
        CREATE OR REPLACE FUNCTION queue_action_event() RETURNS trigger LANGUAGE plpgsql
        SET search_path FROM CURRENT AS $$
        BEGIN
            INSERT INTO event_outbox(event_id, occurred_at) VALUES (NEW.id, NEW.occurred_at);
            RETURN NEW;
        END $$
    """)


def downgrade():
    op.execute("""
        CREATE OR REPLACE FUNCTION queue_action_event() RETURNS trigger LANGUAGE plpgsql
        SET search_path FROM CURRENT AS $$
        BEGIN
            INSERT INTO event_outbox(event_id) VALUES (NEW.id);
            RETURN NEW;
        END $$
    """)
    op.drop_index("ix_outbox_order", table_name="event_outbox")
    op.drop_column("event_outbox", "occurred_at")
    op.create_index(
        "ix_dispatch_ready", "dispatch", ["not_before"], postgresql_where=sa.text("status='ready'")
    )
    op.drop_index("ix_dispatch_pending", table_name="dispatch")
